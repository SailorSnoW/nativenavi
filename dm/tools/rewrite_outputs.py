"""The files dm/tools/patch_nso.py writes for each module that the host's loader reads (dm/host/loader.c): without <module>.fixups.tsv it stops,
without <module>.gates.tsv it registers no gate and runs on"""
from pathlib import Path

FILES = ('patched.bin', 'fixups.tsv', 'gates.tsv')


def missing(folder, modules):
    return [f'{m}.{ext}' for m in modules for ext in FILES if not (Path(folder) / f'{m}.{ext}').is_file()]
