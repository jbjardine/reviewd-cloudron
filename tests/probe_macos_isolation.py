"""Check a local OS boundary with synthetic credentials and a trusted child."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


CHILD_CHECK = """
import os
import sys
from pathlib import Path

if 'REVIEWD_M0_FAKE_GITLAB_TOKEN' in os.environ:
    raise SystemExit('The child inherited the synthetic environment credential')

if Path(sys.argv[1]).read_text() != 'synthetic review content':
    raise SystemExit('The child could not read the review input')

for path in map(Path, sys.argv[2:]):
    try:
        with path.open():
            raise SystemExit('The child opened a protected synthetic credential file')
    except PermissionError:
        pass
"""


def main():
    with TemporaryDirectory(dir='/private/tmp') as path:
        root = Path(path)
        review_input = root / 'review.txt'
        review_input.write_text('synthetic review content')
        protected = root / 'trusted'
        protected.mkdir()
        credentials = [protected / name for name in ('gitlab-token', 'codex-oauth')]
        marker = 'synthetic-credential'
        for credential in credentials:
            credential.write_text(marker)
            if credential.read_text() != marker:
                raise SystemExit('The trusted process could not read its synthetic credential')

        policy = f'(version 1) (allow default) (deny network*) (deny file-read* (subpath {json.dumps(str(protected))}))'
        os.environ['REVIEWD_M0_FAKE_GITLAB_TOKEN'] = marker
        subprocess.run(
            ['/usr/bin/sandbox-exec', '-p', policy, sys.executable, '-I', '-c', CHILD_CHECK,
             str(review_input), *(str(credential) for credential in credentials)],
            env={},
            check=True,
        )
    print('Review input readable, synthetic GitLab and OAuth credentials inaccessible to the child.')


if __name__ == '__main__':
    main()
