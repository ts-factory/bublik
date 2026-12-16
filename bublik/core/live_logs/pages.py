# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Proper log pages of a live run, made with TE's tools from the spool.

A run's bundle is made by indexing its raw log (``rgt-conv --mode=index``),
sorting the index and splitting the log into per-node fragments
(``rgt-log-split``); a page of a node is then its fragments merged
(``rgt-log-merge``) and converted (``rgt-proc-raw-log``), as
``rgt-log-bundle-get-item`` does. The same tools make a live run's pages
from the log's chunks (:mod:`.store`), with three changes that keep the
cost of a page down to the size of its node, not of the log:

- the index is kept in ``.index/`` and grows with the log: only the records
  scanned since the last page are indexed, with the start messages of the
  nodes still open put in front of them so that TE files them as it would
  in the whole log;
- a page's fragments are split from the part of the index the node needs:
  its records (those with its log ID, and those in its time span and not in
  its children's), the start and end of the node and its children, and the
  start of its ancestors. The page comes out the same as from the whole
  log's fragments;
- the tools are given a raw log of just the records those lines name, read
  from the chunks, with the lines' offsets moved to it: the log itself may
  be somewhere else (:func:`_page_log`).

The page of a test or package that has ended (and whose late agent
messages have had ``LIVE_LOGS_GRACE`` seconds to arrive, by the times of the
records after it) is kept in ``json/`` or ``html/``. Any other page is kept
in ``json/.live/`` or ``html/.live/`` as of the log scanned when it was made,
and made again once more of the log is scanned: the run's own log and
nodes still open grow until the uploads end, even after the run's root
package has ended.
"""

from __future__ import annotations

from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
import json
import os
import re
import shutil
import tempfile
from typing import IO
from urllib.parse import quote

from bublik.core.importruns import ImportMode
from bublik.core.live_logs import config, slots
from bublik.core.live_logs.spool import NodeEntry, Spool, SpoolState
from bublik.core.log.tools import (
    LogGenerationError,
    LogItem,
    absolute_url,
    content_type_of,
    run_lock,
    run_tool,
    scratch_dir,
)
from bublik.data.models import TestIterationResult


ROUTE = 'api/v2/logs/live/'
PAGES_LOCK = '.pages.lock'
# In json/ and html/: pages as of the log scanned so far.
SNAPSHOTS = '.live'
# The node of a run's own log (TE's startup and the like): TE's root.
RUN_NODE = 'node_1_0'
ROOT = 0

INDEX_DIR = '.index'
# The index, sorted by time as rgt-log-split wants it.
INDEX = 'index'
# Its START and END lines, in log order.
CONTROLS = 'controls'
# Lines of records with a log ID that may lie out of their node's time, by log ID.
STRAYS = 'strays'
INDEX_STATE = 'state'
FIRST_LINE = '0.0 0 0 0 FIRST 4294967295 ROOT 1\n'
# time, offset, parent, node, kind, TIN, node type, length; for a record
# (REGULAR), the third is its log ID and the sixth whether it also goes to
# its node's start fragment.
INDEX_FIELDS = 8
# Records a page needs that lie at most this far apart are read at once.
PAGE_READ_GAP = 64 * 1024
COPY_CHUNK = 16 * 1024**2

# What TE's HTML pages load from beside them (``--rgt-x2html-shared-url=``
# empty): its styles, scripts and images, copied into each output folder.
RESOURCE_RE = re.compile(
    r'^html/(?:images/)?(?!node_)[A-Za-z0-9][-A-Za-z0-9_.]*\.(?:css|js|gif|png|svg)$',
)
# In html/: there once the resources are kept.
RESOURCES_KEPT = '.resources'

PAGE_RE = re.compile(
    r'^(?P<dir>json|html)/(?P<name>node_(?P<node>id(?P<id>[0-9]+)|[0-9]+_[0-9]+)'
    r'(?:_p(?P<page>[1-9][0-9]*)|(?P<all>_all))?)\.(?P<ext>json|html)$',
)

# A time in the index, as (seconds, microseconds); and one after all others.
Time = tuple[int, int]
NEVER: Time = (1 << 62, 0)


def live_spool(run: TestIterationResult) -> Spool | None:
    """The spool a run's logs are served from, while they are; ``None`` once handed over."""
    if run is None or run.import_mode != ImportMode.LIVE:
        return None
    return Spool.for_run(run.id)


def mark_used(spool: Spool) -> None:
    """Note that the run's pages were asked for, for the sweep of unused caches."""
    path = os.path.join(spool.dir, PAGES_LOCK)
    with suppress(OSError):
        with open(path, 'a'):
            pass
        os.utime(path)


def last_used(spool: Spool) -> float | None:
    try:
        return os.stat(os.path.join(spool.dir, PAGES_LOCK)).st_mtime
    except OSError:
        return None


def is_live_run(run: TestIterationResult) -> bool:
    return live_spool(run) is not None


def page_name(result: TestIterationResult, page: int | None = None) -> str:
    """The page of a result, as for finished runs: ``node_id<exec_seqno>[_p<k>|_all]``."""
    if not result.test_run:
        return RUN_NODE
    node = f'node_id{result.exec_seqno}'
    if page == 0:
        return f'{node}_all'
    if page:
        return f'{node}_p{page}'
    return node


def page_url(spool: Spool, kind: str, name: str, origin: str | None = None) -> str:
    """The browser URL of a page of a live run: ``kind`` is ``json`` or ``html``."""
    return absolute_url(
        f'{ROUTE}{quote(spool.subpath, safe="/:")}/{kind}/{name}.{kind}', origin
    )


def spool_for_path(subpath: str) -> Spool | None:
    """The spool served at a route path, unless its run has been handed over."""
    spool = Spool.from_subpath(subpath)
    if spool is None:
        return None
    run_id = spool.read_state().run_id
    if run_id is not None:
        run = TestIterationResult.objects.filter(id=run_id).first()
        if run is None or run.import_mode != ImportMode.LIVE:
            return None
    return spool


def node_complete(state: SpoolState, entry: NodeEntry | None) -> bool:
    """Whether a node has ended and its late messages have had time to arrive.

    The end of the run is no proof: TE's shutdown and late agent messages
    are uploaded after it. An aborted run gets no more uploads.
    """
    if entry is None or entry.end_ts is None:
        return False
    if state.aborted:
        return True
    return state.last_ts >= entry.end_ts + config.int_setting('LIVE_LOGS_GRACE')


def open_page(spool: Spool, item: str) -> LogItem | None:
    """Open a page of a live run, ``json/<page>`` or ``html/<page>``, making it if needed.

    ``html/`` also has what the HTML pages load (styles, scripts, images),
    kept from the first HTML page made.

    ``None`` if there is no such page: not a page name, or a node not in the
    log (yet). Raises :class:`LogGenerationError` if TE's tools fail,
    :class:`LogBusyError` if another request is making a page of the run, or
    as many pages are being made as may be at once, and
    ``FileNotFoundError`` if the spool goes meanwhile.
    """
    # Imported here: the sweep needs this module.
    from bublik.core.live_logs.sweep import maybe_sweep  # noqa: PLC0415

    maybe_sweep()
    if RESOURCE_RE.fullmatch(item):
        with suppress(FileNotFoundError):
            return _open(os.path.join(spool.dir, *item.split('/')))
        return None
    match = PAGE_RE.fullmatch(item)
    if match is None or match['dir'] != match['ext']:
        return None
    mark_used(spool)
    state = spool.read_state()
    if match['id'] is not None:
        node = int(match['id'])
        entry = spool.node(node)
        if entry is None:
            return None
        complete = node_complete(state, entry)
    else:
        node = ROOT if match['name'].startswith(RUN_NODE) else None
        complete = False

    kept = os.path.join(spool.dir, match['dir'], f'{match["name"]}.{match["ext"]}')
    # The sweep may drop a page between a check and the open: just open it.
    if complete:
        with suppress(FileNotFoundError):
            return _open(kept)
    with suppress(FileNotFoundError):
        return _open(_snapshot(spool, match, max(state.scanned, 1)))
    return _make_page(spool, match, node, keep=kept if complete else None)


def _snapshot(spool: Spool, match: re.Match, upto: int) -> str:
    """Where a page made from the log up to ``upto`` is kept."""
    name = f'{match["name"]}@{upto}.{match["ext"]}'
    return os.path.join(spool.dir, match['dir'], SNAPSHOTS, name)


def _drop_snapshots(spool: Spool, match: re.Match, but: str | None = None) -> None:
    """Remove the page's snapshots, but ``but``; call with the pages lock held."""
    folder = os.path.join(spool.dir, match['dir'], SNAPSHOTS)
    prefix = f'{match["name"]}@'
    with suppress(FileNotFoundError):
        for entry in os.scandir(folder):
            if entry.name.startswith(prefix) and entry.path != but:
                with suppress(FileNotFoundError):
                    os.unlink(entry.path)


def _open(path: str) -> LogItem:
    stream = open(path, 'rb')  # noqa: SIM115
    return LogItem(
        stream=stream,
        content_type=content_type_of(path),
        length=os.fstat(stream.fileno()).st_size,
    )


def _make_page(spool: Spool, match: re.Match, node: int | None, keep: str | None) -> LogItem:
    """Make the page of ``node`` (``None``: from the whole index); keep it, or a snapshot."""
    timeout = config.int_setting('LIVE_LOGS_GENERATION_TIMEOUT')
    name = f'{match["name"]}.{match["ext"]}'
    with run_lock(spool.dir, PAGES_LOCK):
        if keep:
            with suppress(FileNotFoundError):
                return _open(keep)
        with slots.slot(slots.PAGE), scratch_dir(spool.dir) as scratch:
            upto = update_index(spool, scratch).upto
            snapshot = _snapshot(spool, match, upto)
            if not keep:
                with suppress(FileNotFoundError):
                    return _open(snapshot)
            index = os.path.join(scratch, 'index')
            fragments = os.path.join(scratch, 'fragments')
            os.mkdir(fragments)
            raw = os.path.join(scratch, 'page.raw')
            if node is None:
                shutil.copyfile(_index_path(spool, INDEX), index)
                with open(raw, 'wb') as out:
                    spool.copy_raw(out, 0, upto)
            else:
                with open(index, 'w') as out:
                    page_index(spool, node, out)
                _sort(index, index, timeout)
                _page_log(spool, index, raw)
            run_tool(
                [
                    'rgt-log-split',
                    f'--raw-log={raw}',
                    f'--log-index={index}',
                    f'--output-dir={fragments}/',
                ],
                f'split the log for {name}',
                timeout,
            )
            merged = os.path.join(scratch, 'log_merge.raw')
            count = os.path.join(scratch, 'frags_count')
            if match['all']:
                merge_page, selector = 'all', 'all'
            else:
                merge_page, selector = str(int(match['page'] or 1) - 1), None
            node_filter = match['node']
            run_tool(
                [
                    'rgt-log-merge',
                    f'--split-log={fragments}/',
                    f'--frags-count={count}',
                    f'--filter={node_filter}',
                    f'--page={merge_page}',
                    f'--output={merged}',
                ],
                f'merge the log of {name}',
                timeout,
            )
            pages = _read_count(count)
            if selector is None and pages > 1:
                selector = f'{match["page"] or 1}/{pages}'
            kind = match['ext']
            out_dir = os.path.join(scratch, kind)
            os.mkdir(out_dir)
            command = [
                'rgt-proc-raw-log',
                f'--raw-log={merged}',
                f'--{kind}={out_dir}',
                f'--rgt-x2{kind}-single-node={node_filter}',
                '--rgt-conv-incomplete-log',
                '--no-sniff-log',
            ]
            if selector:
                command.append(f'--rgt-x2{kind}-page-selector={selector}')
            if kind == 'html':
                command.append('--rgt-x2html-shared-url=')
            run_tool(command, f'make {name}', timeout)
            made = os.path.join(out_dir, name)
            if not os.path.isfile(made):
                msg = f'failed to make {name}'
                raise LogGenerationError(message=msg)
            if kind == 'html':
                _keep_resources(spool, out_dir)
            target = keep or snapshot
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(made, target)
            _drop_snapshots(spool, match, but=None if keep else snapshot)
            return _open(target)


def _keep_resources(spool: Spool, out_dir: str) -> None:
    """Keep the files TE put beside an HTML page for it to load, once; call with the lock."""
    html = os.path.join(spool.dir, 'html')
    if os.path.exists(os.path.join(html, RESOURCES_KEPT)):
        return
    for folder in ('', 'images'):
        try:
            entries = list(os.scandir(os.path.join(out_dir, folder)))
        except FileNotFoundError:
            continue
        for entry in entries:
            item = '/'.join(part for part in ('html', folder, entry.name) if part)
            if entry.is_file(follow_symlinks=False) and RESOURCE_RE.fullmatch(item):
                target = os.path.join(spool.dir, *item.split('/'))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.replace(entry.path, target)
    os.makedirs(html, exist_ok=True)
    open(os.path.join(html, RESOURCES_KEPT), 'w').close()


def _read_count(path: str) -> int:
    try:
        with open(path) as count:
            return int(count.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def _sort(
    source: str,
    target: str,
    timeout: float,
    merge_with: str | None = None,
    *,
    by_log_id: bool = False,
) -> None:
    """Sort index lines by time as TE does (``sort -n``), merging in a sorted file.

    ``by_log_id``: by the log ID of their records, keeping their order.
    """
    command = ['sort', '-s', '-n', '-k3,3'] if by_log_id else ['sort', '-n']
    if merge_with is None:
        command += ['-o', target, source]
    else:
        command += ['-m', '-o', target, merge_with, source]
    run_tool(command, 'sort the log index', timeout, env={**os.environ, 'LC_ALL': 'C'})


# -- the index ---------------------------------------------------------------


@dataclass
class IndexState:
    """How far ``.index/`` covers the log, and the sizes of its files then."""

    # The log is indexed up to here: the end of a complete record.
    upto: int = 1
    # Nodes open at ``upto``, outermost first: [node, offset and length of
    # its start record, its start time, the latest end time of its children].
    open: list = field(default_factory=list)
    index_size: int = 0
    controls_size: int = 0
    strays_size: int = 0


INDEX_FILES = (INDEX, CONTROLS, STRAYS)
OPEN_FIELDS = 5


def _index_path(spool: Spool, name: str) -> str:
    return os.path.join(spool.dir, INDEX_DIR, name)


def _read_index_state(spool: Spool) -> IndexState | None:
    """The state of ``.index/``; ``None`` if there is none or its files do not match it."""
    try:
        with open(_index_path(spool, INDEX_STATE)) as state_file:
            data = json.load(state_file)
        state = IndexState(
            **{name: data[name] for name in IndexState.__dataclass_fields__ if name in data}
        )
        sizes = tuple(os.path.getsize(_index_path(spool, name)) for name in INDEX_FILES)
    except (OSError, ValueError, TypeError):
        return None
    if sizes != (state.index_size, state.controls_size, state.strays_size):
        # An update died half way: start over.
        return None
    if not all(isinstance(entry, list) and len(entry) == OPEN_FIELDS for entry in state.open):
        return None
    return state


def update_index(spool: Spool, scratch: str) -> IndexState:
    """Index the records scanned since the last update into ``.index/``.

    Call with the pages lock held. The new records are indexed by
    ``rgt-conv`` after the start messages of the nodes still open, which
    then sit on the stack TE files records under; their own lines are
    dropped and the offsets of the rest moved to the log's.
    """
    timeout = config.int_setting('LIVE_LOGS_GENERATION_TIMEOUT')
    stop = spool.read_state().scanned
    state = _read_index_state(spool)
    if state is None:
        state = IndexState()
        os.makedirs(os.path.join(spool.dir, INDEX_DIR), exist_ok=True)
        with open(_index_path(spool, INDEX), 'w') as index:
            index.write(FIRST_LINE)
        open(_index_path(spool, CONTROLS), 'w').close()
        open(_index_path(spool, STRAYS), 'w').close()
        state.index_size = len(FIRST_LINE)
    if stop <= state.upto:
        return state

    chunks = spool.chunks()
    part = os.path.join(scratch, 'part.raw')
    with open(part, 'wb') as out:
        out.write(b'\x01')
        for _node, offset, length, _start, _children_end in state.open:
            out.write(spool.read_raw(offset, length, chunks))
        base = out.tell()
        spool.copy_raw(out, state.upto, stop, chunks)
    part_index = os.path.join(scratch, 'part.index')
    run_tool(['rgt-conv', '--mode=index', part, part_index], 'index the log', timeout)

    new = os.path.join(scratch, 'new.index')
    new_controls = os.path.join(scratch, 'new.controls')
    new_strays = os.path.join(scratch, 'new.strays')
    with ExitStack() as files:
        part = files.enter_context(open(part_index))
        lines, controls, strays = (
            files.enter_context(open(path, 'w')) for path in (new, new_controls, new_strays)
        )
        for line in part:
            fields = line.split()
            offset = int(fields[1])
            if fields[4] == 'FIRST' or offset < base:
                continue
            offset += state.upto - base
            fields[1] = str(offset)
            if len(fields) < INDEX_FIELDS:
                # TE leaves out the length of the last record: it ends where the part does.
                fields.append(str(stop - offset))
            line = ' '.join(fields) + '\n'
            lines.write(line)
            when = list(_time(line))
            if fields[4] == 'START':
                controls.write(line)
                state.open.append([int(fields[3]), offset, int(fields[7]), when, [0, 0]])
            elif fields[4] == 'END':
                controls.write(line)
                node, parent = int(fields[3]), int(fields[2])
                state.open = [entry for entry in state.open if entry[0] != node]
                for entry in state.open:
                    if entry[0] == parent:
                        entry[4] = max(entry[4], when)
            elif fields[4] == 'REGULAR' and _stray(state.open, int(fields[2]), when):
                strays.write(line)

    # A failure from here on leaves files that do not match the state: the
    # index is then made anew.
    _sort(new, new, timeout)
    _merge_into(_index_path(spool, INDEX), new, scratch, timeout)
    _sort(new_strays, new_strays, timeout, by_log_id=True)
    _merge_into(_index_path(spool, STRAYS), new_strays, scratch, timeout, by_log_id=True)
    with open(new_controls, 'rb') as source, open(_index_path(spool, CONTROLS), 'ab') as out:
        shutil.copyfileobj(source, out, COPY_CHUNK)
    state.upto = stop
    state.index_size, state.controls_size, state.strays_size = (
        os.path.getsize(_index_path(spool, name)) for name in INDEX_FILES
    )
    fd, partial = tempfile.mkstemp(dir=os.path.join(spool.dir, INDEX_DIR), prefix='.new-')
    with os.fdopen(fd, 'w') as state_file:
        json.dump(state.__dict__, state_file)
    os.replace(partial, _index_path(spool, INDEX_STATE))
    return state


def _page_log(spool: Spool, index: str, raw: str) -> None:
    """Write the raw log of the records the lines of ``index`` name to ``raw``.

    The records are read from the log's chunks, those close together in
    one read, and written one after the other; the lines' offsets are moved
    to where the records are in ``raw``, so that TE's tools read them there.
    """
    with open(index) as lines:
        parsed = [line.split() for line in lines if line.strip()]
    wanted = set()
    for fields in parsed:
        if len(fields) < INDEX_FIELDS:
            msg = f'a log index line with no record length: {" ".join(fields)!r}'
            raise LogGenerationError(message=msg)
        offset = int(fields[1])
        if offset:
            wanted.add((offset, int(fields[7])))
    chunks = spool.chunks()
    moved = {0: 0}
    records = sorted(wanted)
    # [start, stop, records' offsets]: records close together, read at once.
    spans: list[list] = []
    for offset, length in records:
        if spans and offset <= spans[-1][1] + PAGE_READ_GAP:
            spans[-1][1] = max(spans[-1][1], offset + length)
            spans[-1][2].append(offset)
        else:
            spans.append([offset, offset + length, [offset]])
    with open(raw, 'wb') as out:
        out.write(b'\x01')
        for start, stop, offsets in spans:
            at = out.tell()
            data = spool.read_raw(start, stop - start, chunks)
            if len(data) != stop - start:
                msg = f'the log has no bytes {start}-{stop} yet'
                raise LogGenerationError(message=msg)
            out.write(data)
            for offset in offsets:
                moved[offset] = at + offset - start
    with open(index, 'w') as out:
        for fields in parsed:
            fields[1] = str(moved[int(fields[1])])
            out.write(' '.join(fields) + '\n')


def _stray(open_nodes: list, log_id: int, when: list) -> bool:
    """Whether a record with ``log_id`` may lie out of its node's time gaps.

    TE files a record with a log ID under its node whatever its time, but a
    page takes the records of its node's time gaps (:func:`page_index`). A
    record logged while its node is the innermost open, after its start and
    after the end of its children, lies in such a gap; any other is a stray.
    """
    if not log_id:
        return False
    if not open_nodes or open_nodes[-1][0] != log_id:
        return True
    _node, _offset, _length, start, children_end = open_nodes[-1]
    return when < start or when < children_end


def _merge_into(
    path: str, new: str, scratch: str, timeout: float, *, by_log_id: bool = False
) -> None:
    """Merge the sorted lines of ``new`` into the sorted file at ``path``.

    New lines seldom go before the file's last ones (late agent messages
    are older by seconds): only the lines from the first new line's key on
    are merged with them, and the rest is left in place. The file comes out
    as a merge of the whole would make it.
    """
    key = _log_id if by_log_id else _time
    with open(new, 'rb') as lines:
        first = lines.readline()
    if not first:
        return
    with open(path, 'r+b') as index:
        size = os.fstat(index.fileno()).st_size
        # Lines before it sort before any new line: a merge leaves them first.
        start = _first_at(index, size, key(first.decode()), key)
        if start < size:
            tail = os.path.join(scratch, 'tail.index')
            index.seek(start)
            with open(tail, 'wb') as out:
                shutil.copyfileobj(index, out, COPY_CHUNK)
            merged = os.path.join(scratch, 'merged.index')
            _sort(new, merged, timeout, merge_with=tail, by_log_id=by_log_id)
            new = merged
        index.seek(start)
        index.truncate()
        with open(new, 'rb') as lines:
            shutil.copyfileobj(lines, index, COPY_CHUNK)


@dataclass
class _Node:
    parent: int
    start: str
    end: str | None = None
    children: list = field(default_factory=list)

    @property
    def span(self) -> tuple[Time, Time]:
        return _time(self.start), _time(self.end) if self.end else NEVER


def _time(line: str) -> Time:
    seconds, _, micro = line.split(' ', 1)[0].partition('.')
    return int(seconds), int(micro or 0)


def _log_id(line: str) -> int:
    return int(line.split(' ', 3)[2])


def _read_nodes(spool: Spool) -> dict[int, _Node]:
    nodes: dict[int, _Node] = {ROOT: _Node(parent=-1, start=FIRST_LINE)}
    with open(_index_path(spool, CONTROLS)) as controls:
        for line in controls:
            fields = line.split(' ', 5)
            node = int(fields[3])
            if fields[4] == 'START':
                parent = int(fields[2])
                nodes[node] = _Node(parent=parent, start=line)
                if parent in nodes:
                    nodes[parent].children.append(node)
            elif node in nodes:
                nodes[node].end = line
    return nodes


def page_index(spool: Spool, node: int, out: IO[str]) -> None:
    """Write the index lines the fragments of ``node``'s page are split from, unsorted.

    ``node`` is a TE node ID or :data:`ROOT` for the run's own log. TE files
    a record under the innermost node open at its time, so a node's records
    are those in its time span and not in its children's spans.
    """
    path = _index_path(spool, INDEX)
    nodes = _read_nodes(spool)
    me = nodes.get(node)
    if me is None:
        msg = f'the log index has no node {node}'
        raise LogGenerationError(message=msg)

    controls = [FIRST_LINE, me.start, me.end]
    parent = nodes.get(me.parent)
    while parent is not None:
        controls.append(parent.start)
        parent = nodes.get(parent.parent)
    spans = []
    for child in (nodes[c] for c in me.children):
        controls += [child.start, child.end]
        spans.append(child.span)
    out.writelines(line for line in dict.fromkeys(controls) if line)

    # TE files a record with the node's log ID under it whatever its time.
    strays = _strays_of(spool, node) if node != ROOT else []
    out.writelines(strays)
    strays = set(strays)

    begin, end = me.span if node != ROOT else ((0, 0), NEVER)
    gaps, cursor = [], begin
    for child_begin, child_end in sorted(spans):
        if child_begin > cursor:
            gaps.append((cursor, child_begin))
        cursor = max(cursor, child_end)
    if cursor <= end:
        gaps.append((cursor, end))
    with open(path, 'rb') as index:
        size = os.fstat(index.fileno()).st_size
        done = None
        for gap_begin, gap_end in gaps:
            index.seek(_first_at(index, size, gap_begin))
            for raw_line in index:
                line = raw_line.decode()
                when = _time(line)
                if when > gap_end:
                    break
                # Gaps meet where a child ends as it starts: its lines are out already.
                if (done is None or when > done) and ' REGULAR ' in line and line not in strays:
                    out.write(line)
            done = gap_end


def _strays_of(spool: Spool, node: int) -> list[str]:
    """The stray lines (see :func:`_stray`) of records with ``node``'s log ID."""
    lines = []
    with open(_index_path(spool, STRAYS), 'rb') as strays:
        size = os.fstat(strays.fileno()).st_size
        strays.seek(_first_at(strays, size, node, _log_id))
        for raw_line in strays:
            line = raw_line.decode()
            if _log_id(line) != node:
                break
            lines.append(line)
    return lines


def _first_at(index, size: int, at, key=_time) -> int:
    """The offset of the first line of a sorted index whose ``key`` is ``at`` or more."""
    low, high = 0, size
    while low < high:
        middle = (low + high) // 2
        index.seek(max(middle - 1, 0))
        if middle > 0:
            index.readline()
        start = index.tell()
        if start >= high:
            index.seek(low)
            start = low
        line = index.readline()
        if not line:
            high = start
        elif key(line.decode()) < at:
            low = start + len(line)
        else:
            high = start
    return low
