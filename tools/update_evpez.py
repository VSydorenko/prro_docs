"""Конвеєр оновлення документації ЄВПЕЗ із файлів, скачаних із сайту ДПС.

Використання (з кореня репозиторію):

    python tools/update_evpez.py            # обробити _incoming/
    python tools/update_evpez.py --dry-run  # лише показати, що буде зроблено
    python tools/update_evpez.py --commit   # обробити й закомітити з повідомленням зі «Змісту оновлення»

Що робить:
  1. Визначає кожен файл у _incoming/ за вмістом (назви на сайті ДПС числові).
  2. .docx конвертує pandoc'ом у Markdown (gfm), назву .md бере з правил DOCX_RULES.
  3. .zip розпаковує (імена файлів у UTF-8 або cp866) і дзеркалить у папку з ZIP_RULES:
     файли, яких немає в архіві, видаляються (ДПС прибирає приклади).
  4. .xml/.xsd зберігає в UTF-8 з BOM. Текст, зокрема декларацію encoding="windows-1251",
     не змінює: репозиторій є еталоном для звірки в інших проєктах.
     Інші файли (.signed, .bin, .pdf) копіює байт-у-байт.
  5. Оброблені файли переносить у _incoming/_processed/<час>/.

Що невідоме, не вгадує: невизначений файл або підозріле ім'я в архіві зупиняють конвеєр.
Потрібен pandoc (PANDOC_VERSION); шукається в PATH, у змінній PANDOC або в %LOCALAPPDATA%\\pandoc.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INCOMING = REPO / "_incoming"
DOCS = REPO / "Єдине вікно подання електронної звітності"
LUA_FILTER = Path(__file__).resolve().parent / "docx2md.lua"

# Версія pandoc, якою зроблено поточні .md. Інша версія дасть форматний шум у diff.
PANDOC_VERSION = "3.14"

# Початок заголовка документа (перший непорожній абзац) -> файл .md
DOCX_RULES = [
    ("Опис АРІ Фіскального Сервера", DOCS / "Опис АРІ фіскального сервера контролюючого органу (ЄВПЕЗ).md"),
    ("Доопрацювання ФСКО", DOCS / "Доопрацювання ФСКО (ЄВПЕЗ).md"),
]
CHANGELOG_MD = DOCS / "Доопрацювання ФСКО (ЄВПЕЗ).md"

# Ознака архіву -> папка-дзеркало
ZIP_RULES = [
    # усі файли в корені архіву й це .xsd
    ("xsd", DOCS / "Схеми XSD"),
    # у корені архіву папки, серед них «Приклади»
    ("examples", DOCS / "Приклади"),
]

TEXT_EXT = {".xml", ".xsd"}
BOM = b"\xef\xbb\xbf"
# Дозволені символи в іменах файлів з архіву. Неправильно вгадане кодування дає
# псевдографіку (╨, ╤ тощо), яка сюди не входить — це і є контроль.
SAFE_NAME = re.compile(r"^[\w .,()'’\-–№+/]+$")


class Stop(Exception):
    """Умова, за якої конвеєр зупиняється, нічого не змінивши."""


# ---------- pandoc ----------

def find_pandoc() -> str:
    cands = []
    if os.environ.get("PANDOC"):
        cands.append(os.environ["PANDOC"])
    if shutil.which("pandoc"):
        cands.append(shutil.which("pandoc"))
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "pandoc"
    cands += [str(p) for p in sorted(local.glob("pandoc-*/pandoc.exe"), reverse=True)]
    for c in cands:
        ver = pandoc_version(c)
        if ver == PANDOC_VERSION:
            return c
    if cands:
        found = ", ".join(f"{c} ({pandoc_version(c)})" for c in cands)
        raise Stop(f"Потрібен pandoc {PANDOC_VERSION}, знайдено: {found}")
    raise Stop(f"pandoc {PANDOC_VERSION} не знайдено: https://github.com/jgm/pandoc/releases/tag/{PANDOC_VERSION}")


def pandoc_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8").stdout
    except OSError:
        return "?"
    return out.split()[1] if out else "?"


# ---------- класифікація ----------

def docx_title(path: Path) -> str:
    xml = zipfile.ZipFile(path).read("word/document.xml").decode("utf-8")
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S):
        text = re.sub(r"<[^>]+>", "", p).strip()
        if text:
            return text
    return ""


def zip_entries(path: Path) -> list[tuple[str, zipfile.ZipInfo]]:
    result = []
    for info in zipfile.ZipFile(path).infolist():
        if info.flag_bits & 0x800:
            name = info.filename
        else:
            name = info.filename.encode("cp437").decode("cp866")
        if info.is_dir():
            continue
        if not SAFE_NAME.match(name):
            raise Stop(f"{path.name}: підозріле ім'я файлу в архіві (кодування?): {name!r}")
        result.append((name, info))
    return result


def classify_zip(path: Path, entries) -> Path:
    names = [n for n, _ in entries]
    if names and all("/" not in n and n.lower().endswith(".xsd") for n in names):
        return dict(ZIP_RULES)["xsd"]
    tops = {n.split("/", 1)[0] for n in names if "/" in n}
    if "Приклади" in tops and all("/" in n for n in names):
        return dict(ZIP_RULES)["examples"]
    raise Stop(f"{path.name}: невідома структура архіву, верхні елементи: {sorted(tops) or names[:5]}")


def classify_docx(path: Path) -> Path:
    title = docx_title(path)
    for prefix, target in DOCX_RULES:
        if title.startswith(prefix):
            return target
    raise Stop(f"{path.name}: невідомий документ «{title[:80]}»")


# ---------- перетворення ----------

def to_utf8_bom(data: bytes) -> bytes:
    """Текст оригіналу в UTF-8 з BOM і LF — так XML/XSD завжди лежали в git.

    Сам текст (і декларацію encoding) не змінює. LF явно, а не через core.autocrlf:
    інакше результат залежав би від налаштувань git того, хто запускає.
    """
    if data.startswith(BOM):
        data = data[len(BOM):]
    else:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            m = re.match(rb'<\?xml[^>]*encoding=["\']([\w-]+)["\']', data)
            enc = m.group(1).decode() if m else "windows-1251"
            data = data.decode(enc).encode("utf-8")
    return BOM + data.replace(b"\r\n", b"\n")


def convert_docx(pandoc: str, src: Path, target: Path) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.md"
        subprocess.run(
            [pandoc, "-f", "docx+gfm_auto_identifiers", "-t", "gfm", "--wrap=none", "--eol=lf",
             "--lua-filter", str(LUA_FILTER), "--extract-media", str(Path(tmp) / "media"),
             str(src), "-o", str(out)],
            check=True,
        )
        if (Path(tmp) / "media").exists():
            raise Stop(f"{src.name}: у документі є зображення — конвеєр поки не вміє їх розкладати")
        return out.read_bytes()


# ---------- запис ----------

class Changes:
    """Збирає зміни, нічого не записуючи; apply() записує все разом, коли план готовий."""

    def __init__(self):
        self.added, self.changed, self.removed = [], [], []
        self.paths: set[Path] = set()
        self.data: dict[Path, bytes] = {}

    def write(self, path: Path, data: bytes):
        self.paths.add(path)
        if path.exists():
            current = path.read_bytes()
            if path.suffix.lower() in TEXT_EXT | {".md"}:
                # робоча копія може мати CRLF (core.autocrlf=true) — для git це той самий файл
                current = current.replace(b"\r\n", b"\n")
            if current == data:
                return
            self.changed.append(path)
        else:
            self.added.append(path)
        self.data[path] = data

    def remove(self, path: Path):
        self.paths.add(path)
        self.removed.append(path)

    def apply(self):
        for path, data in self.data.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        for path in self.removed:
            path.unlink()

    def report(self):
        for title, items in (("Додано", self.added), ("Змінено", self.changed), ("Видалено", self.removed)):
            if items:
                print(f"{title} ({len(items)}):")
                for p in items:
                    print(f"  {p.relative_to(REPO).as_posix()}")
        if not (self.added or self.changed or self.removed):
            print("Змін немає: усе вже відповідає скачаним файлам.")


def mirror_zip(path: Path, entries, target_dir: Path, ch: Changes):
    zf = zipfile.ZipFile(path)
    wanted = set()
    root = target_dir.resolve()
    for name, info in entries:
        dest = target_dir / name
        if not dest.resolve().is_relative_to(root):
            raise Stop(f"{path.name}: файл з архіву виходить за межі {target_dir.name}: {name!r}")
        data = zf.read(info)
        if dest.suffix.lower() in TEXT_EXT:
            data = to_utf8_bom(data)
        ch.write(dest, data)
        wanted.add(dest.resolve())
    if target_dir.exists():
        for f in sorted(target_dir.rglob("*")):
            if f.is_file() and f.resolve() not in wanted:
                ch.remove(f)


def changelog_message() -> str:
    """Перший запис «Доопрацювання ФСКО»: дата і зміст оновлення."""
    if not CHANGELOG_MD.exists():
        return "Оновлення документації ЄВПЕЗ"
    lines = CHANGELOG_MD.read_text(encoding="utf-8").splitlines()
    date_re = re.compile(r"^\W*(\d{2}\.\d{2}\.\d{4})\W*$")
    block, date = [], None
    for line in lines:
        m = date_re.match(line)
        if m:
            if date:
                break
            date = m.group(1)
            continue
        if date and line.strip():
            # markdown-екранування (1\. , \<) у повідомленні коміту не потрібне
            block.append(re.sub(r"\\([\\`*_{}\[\]()#+\-.!<>|])", r"\1", line.strip()))
    if not date:
        return "Оновлення документації ЄВПЕЗ"
    return f"Версія {date}\n\n" + "\n".join(block)


# ---------- головне ----------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="нічого не змінювати, лише показати")
    ap.add_argument("--commit", action="store_true", help="закомітити зміни в поточну гілку")
    ap.add_argument("--incoming", type=Path, default=INCOMING)
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

    files = sorted(p for p in args.incoming.iterdir() if p.is_file()) if args.incoming.exists() else []
    if not files:
        print(f"У {args.incoming} немає файлів. Скачайте їх зі сторінки ДПС:")
        print("https://tax.gov.ua/baneryi/programni-rro/opis-ari-fiskalnogo-servera/opis-ari--kontrolyuyuchogo-organu/")
        return 1

    try:
        pandoc = None
        plan = []  # (src, kind, target, entries)
        for f in files:
            ext = f.suffix.lower()
            if ext == ".docx":
                plan.append((f, "docx", classify_docx(f), None))
            elif ext == ".zip":
                entries = zip_entries(f)
                plan.append((f, "zip", classify_zip(f, entries), entries))
            else:
                raise Stop(f"{f.name}: невідомий тип файлу (очікуються .docx і .zip; .doc/.rar — зберегти як .docx/.zip)")
        targets = [t for _, _, t, _ in plan]
        dup = {t for t in targets if targets.count(t) > 1}
        if dup:
            raise Stop(f"Кілька файлів ведуть в одне місце: {[t.name for t in dup]}")

        for src, kind, target, _ in plan:
            print(f"{src.name} -> {target.relative_to(REPO).as_posix()}")

        ch = Changes()
        for src, kind, target, entries in plan:
            if kind == "docx":
                pandoc = pandoc or find_pandoc()
                ch.write(target, convert_docx(pandoc, src, target))
            else:
                mirror_zip(src, entries, target, ch)
    except Stop as e:
        print(f"СТОП: {e}", file=sys.stderr)
        return 2

    print()
    ch.report()
    if args.dry_run:
        return 0
    ch.apply()

    done = args.incoming / "_processed" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    done.mkdir(parents=True)
    for f in files:
        shutil.move(str(f), done / f.name)
    print(f"\nВхідні файли перенесено в {done}")

    if args.commit and ch.paths and (ch.added or ch.changed or ch.removed):
        msg = changelog_message()
        rel = [str(p.relative_to(REPO)) for p in sorted(ch.paths)]
        msg_file = done / "COMMIT_MSG.txt"
        msg_file.write_text(msg + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(REPO), "add", "--", *rel], check=True)
        subprocess.run(["git", "-C", str(REPO), "commit", "--only", "-F", str(msg_file), "--", *rel], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
