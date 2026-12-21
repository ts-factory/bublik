# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

import os.path

import requests

from bublik.core.url import get_fetch_error, get_url


# Basic functions:


def check_url(what, required=False, msg=None, logger=None):
    """
    Return whether the URL exists. URLFetchError is raised if it is impossible to tell.
    """
    try:
        req = get_url(what, raise_for_status=False)
    except requests.exceptions.RequestException as e:
        raise get_fetch_error(what, 'check', e.response) from e
    ok_code = 200
    if req.status_code == ok_code:
        return True
    not_found_code = 404
    if req.status_code != not_found_code:
        raise get_fetch_error(what, 'check', req)
    if logger:
        if required:
            logger.error(msg)
        else:
            logger.info(msg)
    return False


# Special functions:


def check_run_file(file, run, logger=None, required=False):
    return check_url(
        what=os.path.join(run, file),
        msg=f"{file} wasn't found in {run}",
        logger=logger,
        required=required,
    )
