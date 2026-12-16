module github.com/BCBP-SOLUTIONS-FZC-LLC/platform-interop-tests/encryption-probe

go 1.27.5

require github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption v0.0.0

// Relative paths so this go.mod resolves on any machine or CI runner that checks out
// platform-encryption and platform-gincommon as siblings of platform-interop-tests (the layout
// of .github/workflows/interop.yml). run_interop.sh builds from a copy with absolute targets.
// platform-encryption requires platform-gincommon/v2, hence the /v2 replace.
replace github.com/BCBP-SOLUTIONS-FZC-LLC/platform-encryption => ../../platform-encryption

replace github.com/BCBP-SOLUTIONS-FZC-LLC/platform-gincommon/v2 => ../../platform-gincommon
