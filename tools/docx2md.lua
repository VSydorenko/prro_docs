-- Фільтр pandoc для конвертації документів ДПС (docx -> gfm).
--
-- 1. Заголовок документа (стиль Word «Title») pandoc кладе в метадані,
--    і без --standalone він губиться. Повертаємо його першим абзацом.
-- 2. Зміст Word (поле TOC) дає посилання з номером сторінки всередині:
--    [Розділ [2](#розділ)](#розділ). Номер сторінки прибираємо.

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
