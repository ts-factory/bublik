# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

import os.path

import requests

from bublik.core.exceptions import URLFetchError
from bublik.core.url import get_url


# Basic functions:


def check_url(what, required=False, msg=None, logger=None, raise_on_error=False):
    """
    Return whether the URL is available. With raise_on_error, False means that it
    does not exist, and URLFetchError is raised if the server fails to tell it.
    """
    req = get_url(what, raise_for_status=False)
    ok_code = 200
    if req.status_code == ok_code:
        return True
    not_found_code = 404
    if raise_on_error and req.status_code != not_found_code:
        try:
            req.raise_for_status()
        except requests.exceptions.HTTPError as e:
            raise URLFetchError(message=f'failed to check the file: {e}') from e
    if logger:
        if required:
            logger.error(msg)
        else:
            logger.info(msg)
    return False


# Special functions:


def check_run_file(file, run, logger=None, required=False, raise_on_error=False):
    return check_url(
        what=os.path.join(run, file),
        msg=f"{file} wasn't found in {run}",
        logger=logger,
        required=required,
        raise_on_error=raise_on_error,
    )
