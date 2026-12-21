"""Diagnostic checkpoints for read-only commands. Never a source of approval."""

import csv
import hashlib
import io
import os
from uuid import uuid4

from sarex_loader.batch_state import TECHNICAL, _atomic, _json
from sarex_loader.messages import describe
from sarex_loader.russian_reports import _csv_text

MANIFEST = 'проверка.json'
PARTIAL = 'промежуточные.csv'
INVENTORY = 'чтение-PDF.csv'
COLUMNS = ('Run ID', 'Реестр', 'Лист Excel', 'Строка Excel', 'SharePoint ID',
           'Номер инспекции', 'PDF', 'Маршрут', 'ID папки', 'ID PDF в Sarex',
           'Код статуса', 'Код причины', 'Причина', 'Код записи URL')
BATCH = 100


class ReadProgress:
    """Flush bounded CSV blocks; a manifest covers only the durable prefix."""

    def __init__(self, root, command, profile, sheet):
        self.root = root
        self.technical = root / TECHNICAL
        self.command, self.profile = command, profile
        self.run_id = uuid4().hex
        self.stream = None
        self.name = None
        self.rows = 0
        self.total = None
        self.buffer = io.StringIO(newline='')
        self.writer = csv.writer(self.buffer, delimiter=';', quoting=csv.QUOTE_ALL)
        self.state = dict(version=1, run_id=self.run_id, profile=profile, sheet=sheet,
                          command=command, status='RUNNING', files={})
        self.save('Подготовка и чтение дерева')

    def save(self, stage):
        self.state['stage'] = stage
        _atomic(self.technical / MANIFEST, _json(self.state))
        lines = [f'# Итоги {self.profile.upper()}', '', f'Режим: {self.command}.',
                 'Статус запуска: Не завершён', f'ID запуска: {self.run_id}', '',
                 stage, *self.instructions()]
        _atomic(self.root / 'ИТОГИ.md', '\n'.join(lines).encode())

    def instructions(self):
        lines = ['Промежуточные результаты. Запись ссылок не подтверждена.']
        for filename, meta in self.state['files'].items():
            total = f" из {meta['total']}" if meta['total'] is not None else ''
            lines.append(f"- Сохранено записей: {meta['rows']}{total}. "
                         f"Файл `{TECHNICAL}/{filename}`.")
        lines.append('Если проверка прервалась, повторите команду с исходными данными. '
                     'Промежуточный CSV не является планом для загрузки.')
        lines.append('Для прерванного обхода используйте --resume с путём к каталогу '
                     'Gateway, оканчивающемуся на -checkpoint, если он сохранился.')
        return lines

    def begin(self, name, total=None):
        self.close_stream()
        self.rows, self.total, self.name = 0, total, name
        self.digest = hashlib.sha256()
        self.stream = (self.technical / name).open('xb')
        self.buffer.write('\ufeff')
        self.writer.writerow(COLUMNS)
        self.flush()

    def matching(self, total):
        self.begin(PARTIAL, total)

    def flush(self):
        if self.stream is None or not self.buffer.tell():
            return
        data = self.buffer.getvalue().encode()
        self.buffer.seek(0)
        self.buffer.truncate()
        self.stream.write(data)
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.digest.update(data)
        self.state['files'][self.name] = dict(rows=self.rows, total=self.total,
                                              bytes=self.stream.tell(),
                                              sha256=self.digest.hexdigest())
        self.save('Чтение PDF' if self.name == INVENTORY else 'Проверка соответствий')

    def close_stream(self):
        if self.stream is not None:
            try:
                self.flush()
            finally:
                self.stream.close()
                self.stream = None

    def finish(self, status):
        self.close_stream()
        self.state['status'] = status
        _atomic(self.technical / MANIFEST, _json(self.state))

    def record(self, item, *, inventory=False):
        from sarex_loader import interaction

        interaction.progress('Чтение PDF' if inventory else 'Сопоставление с реестром',
                             self.rows, self.total, safe_point=True)
        if inventory and self.name is None:
            self.begin(INVENTORY)
        if inventory:
            row = {}
            status = item.get('reason') or 'PDF_READ'
            reason = item.get('reason')
        elif self.command == 'fill':
            row = item
            status, reason = item['status'], item['reason']
        else:
            candidates = item['excel_candidates']
            row = candidates[0] if len(candidates) == 1 else {}
            status = item['status']
            reason = next(iter(item['reasons']), None)
        url = ('UNCHANGED' if status == 'EXISTING_URL' else
               'UNCONFIRMED' if self.command == 'fill' and status == 'MATCHED' else 'NOT_WRITTEN')
        values = [self.run_id, self.profile, row.get('sheet', self.state['sheet']),
                  row.get('row'), row.get('sharepoint_id', row.get('id')), item.get('number'),
                  item.get('filename', item.get('pdf_name')),
                  item.get('full_path', item.get('path')),
                  item.get('folder_id'), item.get('document_id') or
                  ', '.join(map(str, item.get('remote_document_ids', []))),
                  status, reason, describe(reason) if reason else '', url]
        self.writer.writerow(map(_csv_text, values))
        self.rows += 1
        if self.rows == 1 or self.rows % BATCH == 0:
            self.flush()
