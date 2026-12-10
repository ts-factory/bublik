# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from datetime import datetime
import glob
import logging
import os
import os.path
import re
import subprocess

from celery.utils.log import get_task_logger
from pythonjsonlogger import jsonlogger

from bublik import settings


class TaskFileHandler(logging.FileHandler):
    def __init__(self, task_id, *args, logpath=None, **kwargs):
        if logpath is None:
            date_folder = os.path.join(
                settings.MANAGEMENT_COMMANDS_LOG,
                datetime.now().strftime('runs_%Y.%m.%d'),
            )
            os.makedirs(date_folder, exist_ok=True)
            logpath = os.path.join(date_folder, task_id)
        self.logpath = logpath
        super().__init__(self.logpath, *args, **kwargs)

        formatter = jsonlogger.JsonFormatter(settings.LOGGING['formatters']['json']['format'])
        self.setFormatter(formatter)


class ContinuedImportLogHandler(logging.Handler):
    """
    Write the log of an import that continues an earlier import of a run into
    the log of that import. The import of the complete run is logged in full,
    any other one only with its warnings, its errors and its own lines, those
    logged with the extra 'incremental' attribute. Until settle() tells which
    one the import is, the records are held back.
    """

    def __init__(self, target):
        super().__init__()
        self.target = target
        self.logpath = target.logpath
        self.final = None
        self.held = []

    def emit(self, record):
        if self.final is None:
            self.held.append(record)
        else:
            self.write(record)

    def write(self, record):
        incremental = getattr(record, 'incremental', False)
        if self.final:
            if not incremental:
                self.target.handle(record)
        elif incremental or record.levelno >= logging.WARNING:
            self.target.handle(record)

    def settle(self, final):
        if self.final is not None:
            return
        self.final = final
        held, self.held = self.held, []
        for record in held:
            self.write(record)

    def close(self):
        self.settle(final=False)
        self.target.close()
        super().close()


# The line that starts an import continuing an earlier one in its log
INCREMENTAL_IMPORT_RE = re.compile(r'incremental import (\d+) \(task ([^)]+)\) is started')


def continue_task_log(task_id, continued_task):
    """
    Make the log of the import that a task continues the log of the task:
    the file is renamed after the task in its folder, so that one file holds
    the logs of all imports of the run, and the task logs into it through
    ContinuedImportLogHandler. Return the number of the import of the run,
    or None if there is no log to continue, so that the task has a log of its
    own.
    """
    # A task that is attempted again has renamed the log already
    for name in (task_id, continued_task):
        found = glob.glob(os.path.join(settings.MANAGEMENT_COMMANDS_LOG, '*', name))
        if len(found) == 1:
            break
    else:
        return None

    logpath = os.path.join(os.path.dirname(found[0]), task_id)
    os.replace(found[0], logpath)

    with open(logpath) as f:
        numbers = {
            task: int(number) for number, task in INCREMENTAL_IMPORT_RE.findall(f.read())
        }

    logger = get_task_logger(task_id)
    for h in logger.handlers[:]:
        logger.removeHandler(h)
        h.close()
    logger.addHandler(ContinuedImportLogHandler(TaskFileHandler(task_id, logpath=logpath)))

    return numbers.get(task_id, max(numbers.values(), default=1) + 1)


def settle_task_log(final):
    """
    Tell the log of a task that continues an earlier import whether the task
    imports the complete run (see ContinuedImportLogHandler).
    """
    for handler in get_task_or_server_logger().handlers:
        if isinstance(handler, ContinuedImportLogHandler):
            handler.settle(final)


def get_task_or_server_logger():
    """A helper function to create function specific logger lazily."""
    # Every logger in the celery package inherits from the "celery" logger,
    # and every task logger inherits from the "celery.task" logger.
    task_id = os.getenv('TASK_ID', None)
    if task_id is None:
        return logging.getLogger('bublik.server')

    logger = get_task_logger(task_id)

    if (
        len(logger.handlers) == 1
        and isinstance(logger.handlers[0], (TaskFileHandler, ContinuedImportLogHandler))
        and logger.handlers[0].logpath.endswith(task_id)
    ):
        return logger

    for h in logger.handlers[:]:
        logger.removeHandler(h)
        h.close()
    task_file_handler = TaskFileHandler(task_id)
    logger.addHandler(task_file_handler)
    return logger


def parse_log(error_regex, project_regex, logpath, maxlen=5, offset=0):
    """
    Find the errors and the project name in a log. The errors are looked for
    only from the passed offset in the file, as one file holds the logs of all
    imports of a run imported as its log grows.
    """
    if not os.path.exists(logpath):
        msg = f'Log file {logpath} does not exist'
        raise FileNotFoundError(msg)

    with open(logpath, 'rb') as f:
        raw_lines = f.readlines()

    lines = [line.decode(errors='replace') for line in raw_lines]
    first = 0
    position = 0
    while first < len(raw_lines) and position < offset:
        position += len(raw_lines[first])
        first += 1

    matched = []
    project_name = None
    for index, line in enumerate(lines):
        if index >= first and re.search(error_regex, line):
            preceding_lines = lines[max(first, index - maxlen) : index]
            matched.append('...\n' + ''.join(preceding_lines) + line)
        project_match = re.search(project_regex, line)
        if project_match:
            project_name = project_match.group(1)

    return '\n'.join(matched), project_name


def log_disk_space_usage(logger, msg, options):
    cmd = ['df', options]
    logger.info(msg)
    process = subprocess.run(cmd, check=False, capture_output=True, text=True)
    logger.info(f'{cmd} output:\n{process.stdout}')
