"""Локальный heartbeat только после успешного live polling, без секретов."""

import json
import os
import tempfile
from pathlib import Path

from .backend import timestamp
from .transport import SafeError


class Heartbeat:
    def __init__(self, path, revision, bot_id, mode):
        self.path = Path(path)
        self.revision, self.bot_id, self.mode = revision, bot_id, mode

    def write(self):
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                             prefix=self.path.name + '.', suffix='.tmp', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({'status': 'ok', 'revision': self.revision, 'updatedAt': timestamp(),
                           'botId': self.bot_id, 'mode': self.mode}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
        except OSError:
            raise SafeError('Не удалось обновить heartbeat; проверьте права и свободное место.') from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    raise SafeError('Не удалось удалить временный heartbeat; проверьте права.') from None
