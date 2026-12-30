#!/usr/bin/env python3
"""Mandatory pre-publication check of retained upstream bytes and wrapper derivation."""
import argparse
import json
import sys
import zipfile
import zlib

from prepare_aar import file_sha256, verify_derived


def verify(upstream, prepared, namespace, sbom=None):
    if sbom:
        with open(sbom, encoding='utf-8') as source:
            component = json.load(source)['metadata']['component']
        recorded = {item['alg']: item['content'] for item in component.get('hashes', [])}.get('SHA-256')
        actual = file_sha256(upstream)
        if recorded != actual:
            raise ValueError('Upstream SBOM SHA-256 mismatch: expected ' + str(recorded) + ', actual ' + actual)
    verify_derived(upstream, prepared, namespace)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', required=True)
    parser.add_argument('--input', required=True)
    parser.add_argument('--namespace', required=True, choices=['org.webrtc', 'io.getstream.webrtc'])
    parser.add_argument('--sbom', help='Upstream SBOM already authenticated by gh attestation verify')
    args = parser.parse_args()
    verify(args.upstream, args.input, args.namespace, args.sbom)
    print('Verified upstream bytes and wrapper derivation' + (' against attested SBOM' if args.sbom else ' (no upstream SBOM mapped)'))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, zipfile.BadZipFile,
            zlib.error, RuntimeError, EOFError) as error:
        sys.exit('Upstream verification failed: ' + str(error))
