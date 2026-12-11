-- Фільтр pandoc для конвертації документів ДПС (docx -> gfm).
--
-- 1. Заголовок документа (стиль Word «Title») pandoc кладе в метадані,
--    і без --standalone він губиться. Повертаємо його першим абзацом.
-- 2. Зміст Word (поле TOC) дає посилання з номером сторінки всередині:
--    [Розділ [2](#розділ)](#розділ). Номер сторінки прибираємо.

-- 3. Відступи в прикладах коду Word зроблено нерозривними пробілами (U+00A0).
--    Замінюємо їх звичайними (інакше не працює пошук по тексту) і прибираємо
--    пробіли на початку абзацу — так само робив Writage, яким конвертували раніше.

local NBSP = "\u{00A0}"

local function is_blank(inline)
  if inline.t == "Space" or inline.t == "SoftBreak" then return true end
  return inline.t == "Str" and inline.text:gsub(NBSP, ""):gsub("%s", "") == ""
end

local function normalize_inlines(inlines)
  local out = pandoc.Inlines({})
  for _, el in ipairs(inlines) do
    if el.t == "Str" and el.text:find(NBSP, 1, true) then
      -- "a<NBSP>b" -> Str "a", Space, Str "b"
      local first = true
      for part in (el.text .. NBSP):gmatch("(.-)" .. NBSP) do
        if not first then out:insert(pandoc.Space()) end
        if part ~= "" then out:insert(pandoc.Str(part)) end
        first = false
      end
    else
      out:insert(el)
    end
  end
  -- злиття кількох пробілів підряд
  local merged = pandoc.Inlines({})
  for _, el in ipairs(out) do
    if not (el.t == "Space" and #merged > 0 and merged[#merged].t == "Space") then
      merged:insert(el)
    end
  end
  while #merged > 0 and is_blank(merged[1]) do merged:remove(1) end
  while #merged > 0 and is_blank(merged[#merged]) do merged:remove(#merged) end
  return merged
end

function Para(el)
  el.content = normalize_inlines(el.content)
  if #el.content == 0 then return {} end
  return el
end

function Plain(el)
  el.content = normalize_inlines(el.content)
  return el
end

local function is_page_number(inline)
  if inline.t ~= "Link" then return false end
  local text = pandoc.utils.stringify(inline.content)
  return text:match("^%d+$") ~= nil
end

function Link(el)
  local c = el.content
  local n = #c
  if n > 0 and is_page_number(c[n]) then
    c:remove(n)
    while #c > 0 and (c[#c].t == "Space" or c[#c].t == "SoftBreak") do
      c:remove(#c)
    end
    el.content = c
    return el
  end
end

function Pandoc(doc)
  local title = doc.meta.title
  if title then
    local inlines = pandoc.Inlines(pandoc.utils.type(title) == "Inlines" and title or pandoc.utils.stringify(title))
    doc.blocks:insert(1, pandoc.Para(inlines))
  end
  return doc
end
