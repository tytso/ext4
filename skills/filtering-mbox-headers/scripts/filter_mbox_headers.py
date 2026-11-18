#!/usr/bin/env python3
"""Filter RFC 822 headers from a Unix mbox file.

Retains only the mbox 'From ' envelope line, the allowed headers
(From, To, Subject, Date, Cc, Message-ID), and the message body.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from typing import BinaryIO

ALLOWED_HEADERS = frozenset({
    b'from',
    b'to',
    b'subject',
    b'date',
    b'cc',
    b'message-id',
})


def filter_mbox_headers(infile: BinaryIO, outfile: BinaryIO) -> None:
    """Stream an mbox file from infile to outfile, filtering RFC 822 headers."""
    in_headers = False
    keep_continuation = False

    for line in infile:
        if line.startswith(b'From '):
            in_headers = True
            keep_continuation = False
            outfile.write(line)
            continue

        if in_headers:
            if line in (b'\n', b'\r\n'):
                in_headers = False
                keep_continuation = False
                outfile.write(line)
            elif line.startswith((b' ', b'\t')):
                if keep_continuation:
                    outfile.write(line)
            else:
                colon_idx = line.find(b':')
                if colon_idx != -1:
                    header_name = line[:colon_idx].strip().lower()
                    keep_continuation = header_name in ALLOWED_HEADERS
                    if keep_continuation:
                        outfile.write(line)
                else:
                    # Malformed line in headers; treat as body start to avoid data loss.
                    in_headers = False
                    keep_continuation = False
                    outfile.write(line)
        else:
            outfile.write(line)


def process_file(input_path: str, output_path: str | None, in_place: bool) -> None:
    if in_place:
        if input_path == '-':
            raise ValueError('Cannot use --in-place with stdin.')
        dir_name = os.path.dirname(os.path.abspath(input_path))
        fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix='.filter_mbox_')
        try:
            with open(input_path, 'rb') as infile, os.fdopen(fd, 'wb') as outfile:
                filter_mbox_headers(infile, outfile)
            # Preserve original file permissions
            st = os.stat(input_path)
            os.chmod(tmp_path, st.st_mode)
            os.replace(tmp_path, input_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
    else:
        infile = sys.stdin.buffer if input_path == '-' else open(input_path, 'rb')
        outfile = (
            sys.stdout.buffer
            if (output_path is None or output_path == '-')
            else open(output_path, 'wb')
        )
        try:
            filter_mbox_headers(infile, outfile)
        finally:
            if infile is not sys.stdin.buffer:
                infile.close()
            if outfile is not sys.stdout.buffer:
                outfile.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            'Filter out RFC 822 headers from a Unix mbox file aside from '
            'From, To, Subject, Date, Cc, and Message-ID.'
        )
    )
    parser.add_argument(
        'input',
        nargs='?',
        default='-',
        help='Input mbox file path (default: stdin)',
    )
    parser.add_argument(
        'output',
        nargs='?',
        default=None,
        help='Output mbox file path (default: stdout)',
    )
    parser.add_argument(
        '-i',
        '--in-place',
        action='store_true',
        help='Modify the input mbox file in place',
    )

    args = parser.parse_args()
    if args.in_place and args.output is not None:
        parser.error('Cannot specify both --in-place and an output file.')

    process_file(args.input, args.output, args.in_place)


if __name__ == '__main__':
    main()
