# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Published decoder manifests for campaign writes (FWE parity 2c, spec D5; interfaces.md "Group 5").

Campaigns are cross-model: a campaign names catalog signals, and each car decodes with its own model's manifest.
The campaign routes need, per request, which manifests are published and what each decodes, so they can validate
content against every model in use, check a ``restrictToDecoderManifest`` pin, and report ``coverageByModel``.

Reads: one paginated Scan of the model-manifest table (no GSI on it), and per base in use one ``CURRENT_BUILD``
pointer GetItem plus one ``MANIFEST`` snapshot GetItem. Never the vehicles table and never S3: a published pointer
whose binary is broken is the processor's SKIP case, not something the API can see.
"""
from __future__ import annotations

import os

import campaign_validation

DEFAULT_BASELINE = 'cms-fleet-v3'
PIN_MAX_LEN = 128
DEPRECATED_NOTE = (
    'decoderManifestId is deprecated and ignored: campaigns reach every vehicle model, each car decoding with its '
    "own model's manifest. Set restrictToDecoderManifest to restrict a campaign to one manifest."
)


class ManifestRefusal(Exception):
    """A request the manifest rules refuse; ``code`` goes into the 400 body's ``errors``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def baseline_name() -> str:
    """The baseline manifest every unresolved car falls back to (same env var as the commands Lambda)."""
    name = os.environ.get('FWE_DECODER_MANIFEST_NAME', '').strip()
    return name or DEFAULT_BASELINE


def _int_set(raw, *, what: str, strict: bool) -> frozenset:
    if raw is None:
        return frozenset()
    if not isinstance(raw, (list, set, frozenset, tuple)):
        raise ManifestRefusal('MANIFEST_NO_BINARY', f'{what} must be a list; got {type(raw).__name__} (fail closed)')
    out = set()
    for sid in raw:
        try:
            out.add(int(sid))
        except (ValueError, TypeError):
            if strict:
                raise ManifestRefusal(
                    'MANIFEST_NO_BINARY',
                    f'{what}: entry {str(sid)[:64]!r} is not a valid integer (fail closed)',
                ) from None
    return frozenset(out)


def legacy_manifest_field(body: dict, baseline: str) -> str | None:
    """Spec D5: a body ``decoderManifestId`` equal to the baseline is a no-op with a note; any other value is refused.

    Today's CMS wizard, CS portal and scripts send the baseline name, so it can't be refused. Another value means
    "only this model" to the client, and accepting it while routing cross-model would silently widen the campaign.
    """
    raw = body.get('decoderManifestId') if isinstance(body, dict) else None
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, str) and raw.strip() == baseline:
        return DEPRECATED_NOTE
    shown = str(raw)[:64]
    raise ManifestRefusal(
        'MANIFEST_ID_UNSUPPORTED',
        f'decoderManifestId {shown!r} is no longer accepted: campaigns reach every model. To restrict this '
        f'campaign to one manifest, set restrictToDecoderManifest instead.',
    )


class ManifestContext:
    """What one request knows about published manifests and models (see module docstring)."""

    def __init__(self, decoder_table, baseline: str, models: list, model_refs: dict):
        self._decoder_table = decoder_table
        self.baseline = baseline
        self.models = models
        self.model_refs = model_refs
        self.published: dict = {}      # base -> {baseName, syncId, signalIds, stringSignalIds}
        self._unpublished: set = set()

    # -- loading -----------------------------------------------------------------------------------------------
    def _load_base(self, base: str) -> dict | None:
        """The base's published snapshot, or None when it has no pointer. Raises when a pointer has no snapshot."""
        if base in self.published:
            return self.published[base]
        if base in self._unpublished:
            return None
        ptr = self._decoder_table.get_item(Key={'pk': f'DECODER#{base}#1', 'sk': 'CURRENT_BUILD'}).get('Item')
        sync_id = ptr.get('syncId') if isinstance(ptr, dict) else None
        if not isinstance(sync_id, str) or not sync_id.strip():
            self._unpublished.add(base)
            return None
        snap = self._decoder_table.get_item(Key={'pk': f'DECODER#{sync_id}#1', 'sk': 'MANIFEST'}).get('Item')
        if not isinstance(snap, dict):
            raise ManifestRefusal(
                'MANIFEST_NO_BINARY',
                f'decoder manifest {base} is published as {sync_id} but its MANIFEST snapshot is missing; '
                'campaigns cannot be validated until it is rebuilt',
            )
        entry = {
            'baseName': base,
            'syncId': sync_id,
            'signalIds': _int_set(snap.get('signalIds', []), what=f'{sync_id} signalIds', strict=False),
            'stringSignalIds': _int_set(snap.get('stringSignalIds', []), what=f'{sync_id} stringSignalIds',
                                        strict=True),
        }
        self.published[base] = entry
        return entry

    # -- queries -----------------------------------------------------------------------------------------------
    def base_for_model(self, model_name: str | None) -> tuple:
        """(base, fallbackReason) for a car whose vehicle row names ``model_name`` (spec D2, no S3)."""
        return campaign_validation.resolve_model_base(model_name, self.model_refs, set(self.published), self.baseline)

    def check_pin(self, pin) -> str | None:
        """The normalised pin, or None when absent/blank. Refuses a malformed or unpublished pin."""
        if pin is None:
            return None
        if not isinstance(pin, str):
            raise ManifestRefusal('PIN_INVALID', 'restrictToDecoderManifest must be a string')
        pin = pin.strip()
        if not pin:
            return None
        if '@' in pin or len(pin) > PIN_MAX_LEN:
            raise ManifestRefusal(
                'PIN_INVALID',
                f'restrictToDecoderManifest must be a decoder manifest name (no @, at most {PIN_MAX_LEN} characters)',
            )
        if self._load_base(pin) is None:
            raise ManifestRefusal(
                'PIN_NOT_PUBLISHED',
                f'restrictToDecoderManifest {pin!r} is not a published decoder manifest',
            )
        return pin

    def in_use_bases(self, pin: str | None = None) -> list:
        """Bases cars can be on: the pin alone, else the baseline plus every ACTIVE model's resolved base."""
        if pin:
            return [pin]
        bases = {self.baseline}
        for name in self.model_refs:
            bases.add(self.base_for_model(name)[0])
        return sorted(bases)

    def validation_sets(self, pin: str | None = None) -> tuple:
        """(manifest_ids, string_ids) to validate content with: CONDITION_SIGNAL_UNDECODABLE then means no in-use
        manifest decodes the condition, and an undecodable warning means no model decodes the signal."""
        manifest_ids: set = set()
        string_ids: set = set()
        for base in self.in_use_bases(pin):
            entry = self.published[base]
            manifest_ids |= entry['signalIds']
            string_ids |= entry['stringSignalIds']
        return frozenset(manifest_ids), frozenset(string_ids)

    def known_signal_ids(self) -> frozenset:
        """Signals in any loaded published snapshot (spec D5: known = in the catalog or in a published manifest)."""
        out: set = set()
        for entry in self.published.values():
            out |= entry['signalIds']
        return frozenset(out)

    def coverage(self, content: dict, campaign_name: "str | None" = None) -> list:
        """``coverageByModel`` for content (a ``restrictToDecoderManifest`` key in it applies)."""
        return campaign_validation.coverage_by_model(content, self.models, dict(self.published), self.baseline, campaign_name=campaign_name)


def load_manifest_context(decoder_table, model_table, baseline: str | None = None) -> ManifestContext:
    """Read the model rows and every in-use base's pointer and snapshot (module docstring). Raises
    ``ManifestRefusal('MANIFEST_NO_BINARY')`` when the baseline is unpublished (every fallback lands there)."""
    baseline = (baseline or baseline_name()).strip() or DEFAULT_BASELINE
    models: list = []
    kwargs: dict = {}
    for _ in range(1000):
        resp = model_table.scan(**kwargs)
        models.extend(resp.get('Items', []))
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            break
        kwargs['ExclusiveStartKey'] = lek
    else:
        raise ManifestRefusal('MANIFEST_NO_BINARY', 'model-manifest scan did not finish in 1000 pages (fail closed)')
    ctx = ManifestContext(decoder_table, baseline, models, campaign_validation.select_active_models(models))
    if ctx._load_base(baseline) is None:
        raise ManifestRefusal(
            'MANIFEST_NO_BINARY',
            f'decoder manifest {baseline} has no built binary CMS can send to cars',
        )
    for ref in sorted({r for r in ctx.model_refs.values() if r}):
        ctx._load_base(ref)
    return ctx
