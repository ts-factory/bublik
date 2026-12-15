# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

import contextlib
from datetime import datetime
import gzip
import logging
import os
import os.path
import re
import shutil
import stat
import subprocess
import tempfile
import time

from celery.utils.log import get_task_logger
from pythonjsonlogger import jsonlogger

from bublik import settings


COMPRESSED_LOG_SUFFIX = '.gz'
COMPRESSED_LOG_TMP_SUFFIX = COMPRESSED_LOG_SUFFIX + '.tmp'


class TaskFileHandler(logging.FileHandler):
    def __init__(self, task_id, *args, **kwargs):
        date_folder = os.path.join(
            settings.MANAGEMENT_COMMANDS_LOG,
            datetime.now().strftime('runs_%Y.%m.%d'),
        )
        os.makedirs(date_folder, exist_ok=True)
        self.logpath = os.path.join(date_folder, task_id)
        super().__init__(self.logpath, *args, **kwargs)

        formatter = jsonlogger.JsonFormatter(settings.LOGGING['formatters']['json']['format'])
        self.setFormatter(formatter)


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
        and isinstance(logger.handlers[0], TaskFileHandler)
        and logger.handlers[0].logpath.endswith(task_id)
    ):
        return logger

    for h in logger.handlers[:]:
        logger.removeHandler(h)
        h.close()
    task_file_handler = TaskFileHandler(task_id)
    logger.addHandler(task_file_handler)
    return logger


def parse_log(error_regex, project_regex, logpath, maxlen=5):
    if not os.path.exists(logpath):
        msg = f'Log file {logpath} does not exist'
        raise FileNotFoundError(msg)

    with open_local_log(logpath) as f:
        matched = []
        project_name = None

        lines = f.readlines()
        for index, line in enumerate(lines):
            if re.search(error_regex, line):
                preceding_lines = lines[max(0, index - maxlen) : index]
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


def open_local_log(logpath):
    """Open the task log for reading as text, whether it is compressed or not."""
    if str(logpath).endswith(COMPRESSED_LOG_SUFFIX):
        return gzip.open(logpath, 'rt')
    return open(logpath)


def compress_local_log(logpath):
    """
    Replace the task log with its gzip-compressed copy keeping its permissions and
    modification time. Returns the path to the compressed log.
    """
    compressed_logpath = logpath + COMPRESSED_LOG_SUFFIX
    log_stat = os.stat(logpath)

    # The log stays readable until its compressed copy is complete. The copy is
    # made in a file of its own, so that compressions of the same log run at the
    # same time do not write into one file.
    tmp_fd, tmp_logpath = tempfile.mkstemp(
        prefix=os.path.basename(logpath) + '.',
        suffix=COMPRESSED_LOG_TMP_SUFFIX,
        dir=os.path.dirname(logpath),
    )
    os.close(tmp_fd)
    try:
        with open(logpath, 'rb') as log, gzip.open(tmp_logpath, 'wb') as compressed_log:
            shutil.copyfileobj(log, compressed_log)
        os.chmod(tmp_logpath, stat.S_IMODE(log_stat.st_mode))
        os.utime(tmp_logpath, ns=(log_stat.st_atime_ns, log_stat.st_mtime_ns))
        os.replace(tmp_logpath, compressed_logpath)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp_logpath)
        raise

    # The log may have been already removed by a compression run at the same time
    with contextlib.suppress(FileNotFoundError):
        os.remove(logpath)
    return compressed_logpath


def compress_old_local_logs(older_than_days, basedir):
    """
    Compress the task logs in the passed directory and its nested ones that have not
    been modified for more than the passed number of days. A log that fails to be
    compressed is left as is.

    Returns the number of compressed logs, their total size before and after
    compression and the list of errors of the logs that failed to be compressed.
    """
    border = time.time() - older_than_days * 24 * 60 * 60

    compressed = 0
    size_before = 0
    size_after = 0
    errors = []
    for dirpath, _dirs, files in os.walk(basedir):
        for filename in files:
            if filename.endswith((COMPRESSED_LOG_SUFFIX, COMPRESSED_LOG_TMP_SUFFIX)):
                continue
            logpath = os.path.join(dirpath, filename)
            try:
                log_stat = os.lstat(logpath)
                if not stat.S_ISREG(log_stat.st_mode) or log_stat.st_mtime >= border:
                    continue
                compressed_logpath = compress_local_log(logpath)
                compressed_size = os.path.getsize(compressed_logpath)
            except FileNotFoundError:
                # Compressed by a compression run at the same time
                continue
            except OSError as e:
                errors.append(f'{logpath}: {e}')
                continue
            compressed += 1
            size_before += log_stat.st_size
            size_after += compressed_size

    return compressed, size_before, size_after, errors
