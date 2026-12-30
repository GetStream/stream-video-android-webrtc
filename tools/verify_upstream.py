#!/usr/bin/env python3
"""Mandatory pre-publication check of retained upstream bytes and wrapper derivation."""
import argparse
import json
import sys
import zipfile

from prepare_aar import ZIP_READ_ERRORS, file_sha256, verify_derived


def verify(upstream, prepared, namespace, sbom=None):
    if sbom:
        with open(sbom, encoding='utf-8') as source:
            document = json.load(source)
        if not isinstance(document, dict):
            raise ValueError('Invalid upstream SBOM: document is not an object')
        metadata = document.get('metadata')
        if not isinstance(metadata, dict):
            raise ValueError('Invalid upstream SBOM: metadata is not an object')
        component = metadata.get('component')
        if not isinstance(component, dict):
            raise ValueError('Invalid upstream SBOM: metadata.component is not an object')
        hashes = component.get('hashes', [])
        if not isinstance(hashes, list):
            raise ValueError('Invalid upstream SBOM: component.hashes is not an array')
        recorded = {}
        for item in hashes:
            if not isinstance(item, dict) or not isinstance(item.get('alg'), str) \
                    or not isinstance(item.get('content'), str):
                raise ValueError('Invalid upstream SBOM: each hash requires string alg and content')
            recorded[item['alg']] = item['content']
        recorded = recorded.get('SHA-256')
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
    except (ValueError, OSError, KeyError, TypeError, zipfile.BadZipFile) + ZIP_READ_ERRORS as error:
        sys.exit('Upstream verification failed: ' + str(error))
