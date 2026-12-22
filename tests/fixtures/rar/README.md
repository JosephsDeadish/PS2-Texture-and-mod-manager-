# RAR test fixtures

- `testfile.rar5.rar` is from [ssokolow/rar-test-files](https://github.com/ssokolow/rar-test-files/tree/16b785c2b1b504e99fc307676e5369a26d3ce060). Its `testfile.txt` payload is `Testing 123\n`. The archive content is released under CC0 1.0; see the upstream `LICENSE.md`.
- `rar3-symlink-unix.rar` is from [markokr/rarfile](https://github.com/markokr/rarfile/blob/master/test/files/rar3-symlink-unix.rar), whose repository is licensed under ISC. It contains two Unix symlink entries and a regular file. It is included to verify unsafe RAR links are rejected before extraction.

SHA-256:

- `testfile.rar5.rar`: `a546b39c1aa42669543ef81f5ec8c4ef49fc7c2e5b8d08ab10549e919996e1a4`
- `rar3-symlink-unix.rar`: `146d979ca2a659e74712a8b259a47d198af8e94f95f94599ad7d31f0f0bb2a14`

The ISC license notice for the RAR 3 fixture source:

Copyright (c) 2005-2026 Marko Kreen <markokr@gmail.com>

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
