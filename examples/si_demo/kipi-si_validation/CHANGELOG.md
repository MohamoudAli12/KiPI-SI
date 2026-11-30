# Changelog

All notable changes to this board are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
versions follow [Semantic Versioning](https://semver.org/) adapted for hardware:
MAJOR = new PCB (fabrication change), MINOR = assembly/BOM change, PATCH = documentation only.

`kirelease.py --release auto` (or the Release job in Release.kicad_jobset) picks the bump from the sections under
[Unreleased]: `### Removed` or `### Breaking` -> major, `### Added` or
`### Changed` -> minor, anything else -> patch.

## [Unreleased]

### Added
- Initial design.
