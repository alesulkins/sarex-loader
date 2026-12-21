"""One foreground job at a time. Only the main Qt thread owns widgets."""

import threading
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QThread, Signal

from sarex_loader import desktop_backend as backend
from sarex_loader import interaction
from sarex_loader.api_models import ApiError
from sarex_loader.messages import describe
from sarex_loader.safety import ValidationError


@dataclass
class Question:
    kind: str
    data: object
    ready: threading.Event = field(default_factory=threading.Event)
    answer: object = None


class Worker(QThread):
    question = Signal(object)
    advanced = Signal(str, int, int)

    def __init__(self, task):
        super().__init__()
        self.task = task
        self.cancelled = threading.Event()
        self.report_root = None
        self.result = self.report = None
        self.error = ''
        self.last = 0

    def progress(self, stage, done, total):
        now = time.monotonic()
        if total and done and done < total and now - self.last < .10:
            return
        self.last = now
        self.advanced.emit(stage, done, total)

    def ask(self, kind, data):
        if self.cancelled.is_set():
            return None
        request = Question(kind, data)
        self.question.emit(request)
        request.ready.wait()
        return None if self.cancelled.is_set() else request.answer

    def review(self, files, accepted, working):
        items = list(backend.review_rows(files, accepted, working))
        choices = {data['PDF']: None for data, _, _ in items}
        if items:
            indices = self.ask('review', (items, working))
            if indices is None:
                self.cancelled.set()
                return choices
            for index in indices:
                data, row, enabled = items[index]
                if not enabled or choices[data['PDF']] is not None:
                    raise ValidationError('Выберите только одну доступную строку для каждого PDF.')
                choices[data['PDF']] = row
        return choices

    def run(self):
        try:
            with interaction.connected(self):
                self.result = backend.execute(self.task, self)
            if isinstance(self.result, dict) and self.result.get('output_directory'):
                self.report_root = self.result['output_directory']
                self.report = backend.read_report(self.report_root)
        except (KeyboardInterrupt, EOFError):
            self.error = 'Работа остановлена. Сохраните отчёт и журнал для продолжения.'
        except ValidationError as exc:
            self.error = describe(str(exc))
        except ApiError as exc:
            self.error = 'Ошибка Sarex · ' + exc.code.value + '. Проверьте отчёт перед повтором.'
        except OSError:
            self.error = 'Проверьте доступ к файлам и закройте книгу в Excel.'
        except Exception as exc:
            # Raw exceptions may contain credentials, server data or untrusted markup.
            self.error = f'Сбой обработки ({type(exc).__name__}). Проверьте журнал запуска.'
