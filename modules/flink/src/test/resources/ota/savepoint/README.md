<!-- SPDX-License-Identifier: Apache-2.0 -->
# OTA savepoint fixtures (codec format v1)

One RocksDB snapshot per stateful OTA operator (`<uid>-v1.snapshot`), restored by `OtaSavepointFixtureTest`.
Regenerate from `modules/flink` with
`mvn -o -q test -Dtest=OtaSavepointFixtureWriterTest -Dota.savepoint.regenerate=true`.
A regenerated fixture is a state-shape change: bump the affected codec's format version in `OtaCodecs`
(state written by the old version must still restore) and add a review note explaining the change.
