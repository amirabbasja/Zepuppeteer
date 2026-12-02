"""Install official Ubuntu Tesseract packages under data/ocr without root."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--destination', type=Path, default=Path(__file__).resolve().parents[1] / 'data/ocr')
    args = parser.parse_args(argv)
    if not shutil.which('apt-get') or not shutil.which('dpkg-deb'):
        parser.error('This local installer requires Ubuntu/Debian apt-get and dpkg-deb; otherwise install Tesseract normally.')
    destination = args.destination.expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='zepuppeteer-ocr-packages-') as directory:
        subprocess.run(['apt-get', 'download', 'tesseract-ocr', 'libtesseract5', 'liblept5', 'tesseract-ocr-eng'],
                       cwd=directory, check=True)
        for package in Path(directory).glob('*.deb'):
            subprocess.run(['dpkg-deb', '--extract', str(package), str(destination)], check=True)
    libraries = ':'.join(str(path) for path in (destination / 'usr/lib').glob('*-linux-gnu'))
    environment = {**os.environ, 'LD_LIBRARY_PATH': libraries + ':' + os.environ.get('LD_LIBRARY_PATH', ''),
                   'TESSDATA_PREFIX': str(destination / 'usr/share/tesseract-ocr/5/tessdata')}
    subprocess.run([str(destination / 'usr/bin/tesseract'), '--version'], env=environment, check=True)
    print(f'Local OCR installed: {destination}')


if __name__ == '__main__':
    main()
