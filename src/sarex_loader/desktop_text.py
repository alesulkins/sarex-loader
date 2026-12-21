"""Read-only presentation of reports. Never interpret filenames or cells as HTML."""

import re
from html import escape, unescape

from sarex_loader.preview_matching import LEVEL_LABELS
from sarex_loader.recursive_gateway import PROFILE_ROOTS

PATH_KEYS = ('Полный путь в Sarex', 'Папка или ожидаемый путь', 'Маршрут')
LEVELS = {LEVEL_LABELS['STRICT']: '1 · Полное совпадение',
          LEVEL_LABELS['NUMBER_DATE']: '2 · Номер и дата',
          LEVEL_LABELS['NUMBER_ONLY']: '3 · Только номер'}
ROOT_NAMES = {name.casefold().replace('ё', 'е') for _, name in PROFILE_ROOTS.values()}
SEPARATOR = ' → '


def short_path(value):
    """Keep the first actual profile root and all descendants, including slashes in names."""
    parts = value.split(SEPARATOR)
    for i, part in enumerate(parts):
        if part.casefold().replace('ё', 'е') in ROOT_NAMES:
            return SEPARATOR.join(parts[i:])
    return value


def short_line(line):
    """A dialog line may also contain a filename, row number or a choice label."""
    anchor = re.search(r'(?:\broot|\bID:\d+) → ', line)
    return line[:anchor.start()] + short_path(line[anchor.start():]) if anchor else line


def cell_text(row, key):
    value = row.get(key, '')
    if key in PATH_KEYS:
        return short_path(value)
    if key == 'Уровень сопоставления':
        return LEVELS.get(value, value)
    if key.startswith('Кандидаты:'):
        return '\n'.join(short_line(s) for s in value.splitlines())
    return value


def status_color(row):
    code = row.get('Код статуса')
    if code in ('MATCHED', 'READY_BY_METADATA', 'UPLOADED_AND_SAVED', 'METADATA_MATCH',
                'EXISTING_URL', 'RESUME_ALREADY_HAS_URL'):
        return '#176447'
    if (row.get('Совпадение') or code in (
            'MONTH_CREATION_REQUIRED', 'MONTH_REQUIRED', 'REMOTE_DOCUMENT_EXISTS',
            'MANUAL_CONFIRMATION_REQUIRED', 'ROW_SKIPPED', 'ROUTE_DECLINED', 'PLAN_CANCELLED')):
        return '#945000'
    return '#a33034'


def _text(value):
    return escape(value).replace('\n', '<br>')


def _paragraph(body, gap=5):
    return f'<p style="margin:0 0 {gap}px 0; line-height:125%">{body}</p>'


def _heading(value):
    return _paragraph(f'<b style="font-size:16px;color:#21383F">{_text(value)}</b>', 7)


def row_card(row):
    """Short summary for the PDF and result cells, also used to review a proposed route."""
    parts = []
    number = row.get('Номер инспекции')
    title = row.get('PDF') or (f'Инспекция № {number}' if number else '')
    if title:
        parts.append(_heading(title))
    status = row.get('Результат') or row.get('Совпадение')
    level = cell_text(row, 'Уровень сопоставления')
    if status:
        line = f'<b style="color:{status_color(row)}">{_text(status)}</b>'
        if level and level != LEVEL_LABELS['NONE']:
            line += ' &nbsp; · &nbsp; Уровень ' + _text(level)
        parts.append(_paragraph(line))

    def field(name, value):
        if value:
            parts.append(_paragraph(f'<b style="color:#284F5C">{name}</b> &nbsp; {_text(value)}'))

    if row.get('Причина') != status:
        field('Причина', row.get('Причина'))
    field('Что делать', row.get('Что делать') or row.get('Что проверить'))
    field('Куда переместить', row.get('Куда переместить'))
    route = next((cell_text(row, k) for k in PATH_KEYS if row.get(k)), '')
    field('Путь', route)
    sheet = row.get('Лист Excel') or row.get('Лист')
    index = row.get('Строка Excel') or row.get('Строка')
    location = [sheet, f'строка {index}' if index else '', row.get('Офис'), row.get('Подрядчик')]
    field('Excel', '  ·  '.join(filter(None, location)))
    pdf_date = row.get('Дата PDF', '')[:10]
    excel_date = row.get('Дата Excel', '')[:10]
    if pdf_date and excel_date and pdf_date != excel_date:
        field('Даты', f'PDF {pdf_date}  ·  Excel {excel_date}')
    else:
        field('Дата', pdf_date or excel_date)
    ids = [('SharePoint', 'SharePoint ID'), ('папка', 'ID папки'), ('PDF', 'ID PDF в Sarex')]
    if not row.get('ID папки'):
        ids.append(('родитель', 'ID родителя'))
    field('ID', '  ·  '.join(f'{name} {row[key]}' for name, key in ids if row.get(key)))
    if 'Код записи URL' in row or row.get('Запись URL') != 'Не записан':
        field('Запись URL', row.get('Запись URL'))
    if row.get('Код статуса') == 'AMBIGUOUS':
        candidates = next((v for k, v in row.items() if k.startswith('Кандидаты:')), '')
        locations = [line.partition(' | ')[0] for line in candidates.splitlines()]
        field('Строки-кандидаты', '\n'.join(locations))
    field('Перемещение', row.get('Локальное перемещение'))
    field('Проверка', row.get('Детали проверки'))
    return ''.join(parts)


# The report writer uses literal() for customer text. Decode only that wrapper,
# then escape its contents again. No HTML, images or active links from a report.
_LITERAL = re.compile(r'<code>([^<]*)</code>')
_INLINE = re.compile(r'\*\*([^*]+)\*\*|\x60([^\x60]+)\x60|\[([^]]+)\]\(([^)]+)\)')


def _inline(value):
    def format_token(match):
        bold, code, name, target = match.groups()
        if bold:
            return f'<b>{bold}</b>'
        if code:
            return f'<span style="color:#284F5C;background-color:#E4E6E3">{code}</span>'
        return name if name == target else f'{name} ({target})'

    return _INLINE.sub(format_token, escape(value))


def _plan_line(line):
    tokens = _LITERAL.split(line)
    # A destination follows an arrow, or stands alone with its parent ID.
    # Do not shorten local moves, PDF names or arbitrary workbook values.
    for i in range(1, len(tokens), 2):
        value = unescape(tokens[i])
        if ((i == 3 and tokens[2] == SEPARATOR and not value.lower().endswith('.pdf'))
                or (i == 1 and len(tokens) == 3 and tokens[2].startswith((' (parent_id=', ' — ')))):
            value = short_path(value)
        tokens[i] = value
    return ''.join(_text(part) for part in tokens)


def report_html(text, *, plan=False):
    """Format the limited Markdown used by ИТОГИ.md and ПЛАН.md."""
    blocks = []
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith(('# ', '## ', '### ')):
            blocks.append(_heading(line.lstrip('# ')))
            continue
        bullet = line.startswith('- ')
        if bullet:
            line = line[2:]
        if plan:
            # Keep raw paths, underscores, IDs and punctuation literal in consent dialogs.
            body = _plan_line(line)
        else:
            body = _inline(short_line(line))
        if bullet:
            body = '<b style="color:#94735E">•</b> &nbsp;' + body
        elif line.endswith(':'):
            body = f'<b style="color:#284F5C">{body}</b>'
        blocks.append(_paragraph(body, 6 if bullet else 9))
    return ''.join(blocks)
