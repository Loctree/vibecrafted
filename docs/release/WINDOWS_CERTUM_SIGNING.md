# Windows Authenticode signing (Certum hardware certificate)

The Windows MSI/EXE carriers are built **unsigned** in CI
(`.github/workflows/install-windows.yml`, job `windows-installers`). CI never
sees the code-signing key: the Certum certificate lives on a hardware
smartcard (Certum Code Signing 2021 CA, unlocked through proCertum
CardManager), so Authenticode signing is an operator step on the machine
that holds the card.

Two pieces implement it:

| Piece                              | Runs on                           | Role                                                                                                                                                                |
| ---------------------------------- | --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scripts/sign-windows-release.ps1` | Windows signing host (PS 5.1 / 7) | Signs a staging directory with `signtool`, verifies every file with `signtool verify /pa`, rewrites checksums only after all files verified, writes a host receipt. |
| `scripts/windows_signing.py`       | Release machine (macOS/Linux/Win) | Plans, stages over SSH (or runs locally), retrieves, and **re-verifies** everything locally before writing `windows-signing-receipt.json`.                          |

Both fail closed. Nothing is ever skipped silently: a missing tool, a bad
thumbprint, a signing error, a verification error or a cancelled PIN prompt
aborts the run with a non-zero exit and no signed artifact is accepted.

## Release flow

1. **CI builds unsigned drafts.** Download the tag's `windows-x64-release`
   artifact (`Vibecrafted_<version>-<date>-<sha8>-windows-x64.msi`/`.exe`, their
   `.sha256` sidecars and the product-key-signed `windows-release.json`) into a
   fresh directory, e.g. `dist/windows-unsigned/`. When `windows-release.json`
   is present the wrapper refuses any draft whose hash differs from the
   CI-attested MSI/EXE (the bytes the native install jobs exercised) and records
   the binding in its receipt. It does not check `windows-release.json.sig`.
2. **Plan (offline).**

   ```bash
   export VC_WIN_CERT_THUMBPRINT="<40-hex SHA-1 thumbprint of the card certificate>"
   python3 scripts/windows_signing.py --staging-dir dist/windows-unsigned \
     --mode ssh --plan-only
   ```

   The plan validates the thumbprint (40 hex), the timestamp URL
   (`http://` or `https://`), refuses already-signed or checksum-mismatched
   drafts, and prints the signing order.

3. **Sign on the card host** with `scripts/windows_signing.py --mode ssh`.

   ```bash
   python3 scripts/windows_signing.py --staging-dir dist/windows-unsigned \
     --output-dir dist/windows-signed --mode ssh --ssh-host "$VC_WIN_SIGN_HOST"
   ```

   The wrapper creates a fresh relative staging directory on the host
   (`vc-signing-<utc>-<rand>`, or `--remote-dir`), copies the drafts and the
   signer script with `scp -B`, runs the signer via
   `ssh -o BatchMode=yes <host> powershell -EncodedCommand ...`, copies back the
   signed files, `.sha256` sidecars, `SHA256SUMS.windows` and the host receipt,
   then removes the remote staging directory (`--keep-remote` keeps it).
   On the card host itself use `--mode local` instead (requires `powershell`).

4. **Local re-verification** (automatic). The wrapper refuses the result unless:
   the signed artifact set equals the plan; the host signed in plan order;
   the host's pre-sign hashes equal the local drafts; every post-sign hash
   differs from the draft and equals the host-verified hash; every file
   carries an Authenticode structure (PE security directory / MSI
   `DigitalSignature` stream); every `.sha256` sidecar and `SHA256SUMS.windows`
   match the signed bytes. The host checks that each signature is `Valid`,
   uses the requested certificate, and carries a timestamp issued during
   RFC 3161 signing. It records the signer and timestamp authority subjects.
   The wrapper then writes `windows-signing-receipt.json`
   (schema `io.vetcoders.vibecrafted.windows-signing-receipt.v1`) with
   `sha256_before`, `sha256_after`, signed-file verification evidence, and
   `verified: true` per artifact. Receipts from older signers without this
   evidence cannot generate a verified release manifest.

5. **Generate the publication manifest.** Keep the original CI manifest and
   its detached signature in `dist/windows-unsigned/`. Stage the signed
   installers and their new sidecars in `dist/` with the original CI
   Runtime Pack, its checksum and signature, and the signing receipt.

   ```bash
   cp dist/windows-signed/*-windows-x64.msi dist/windows-signed/*-windows-x64.exe \
     dist/windows-signed/*-windows-x64.msi.sha256 dist/windows-signed/*-windows-x64.exe.sha256 \
     dist/windows-signed/windows-signing-receipt.json dist/
   cp dist/windows-unsigned/*-win32-x64.tar.gz{,.sha256,.sig} dist/
   python3 scripts/windows_release_manifest.py \
     --directory dist \
     --public-key vibecrafted-core/vibecrafted_core/trust/vibecrafted-signing-v1.pub \
     --ci-manifest dist/windows-unsigned/windows-release.json \
     --signing-receipt dist/windows-signing-receipt.json \
     --require-authenticode
   ```

   This writes a new `dist/windows-release.json` with the signed installer
   hashes and per-installer Authenticode evidence, bound to the product-key
   signature on the original CI manifest and its unsigned installer hashes.
   The new JSON is a publication manifest. The detached product-key signature
   stays with the original CI manifest. `recorded_at` is the receipt time.

6. **Publish the signed release.** After installing and uninstalling both
   signed installers on clean Windows, run
   `VIBECRAFTED_REQUIRE_WINDOWS_AUTHENTICODE=1 make publish-release` with the
   rest of the release assets staged. The publisher checks the manifest,
   receipt and artifact binding before upload and against the downloaded draft
   before publication. A present receipt always activates validation. With
   unsigned installers and no receipt, the usual unsigned publication path
   remains available.

## Signing order

Discovery is non-recursive (top-level `*.exe` and `*.msi`). Order is
deterministic and nested-first, identical in both scripts:

1. **inner**: any `.exe` that is not an installer;
2. **msi**: `.msi` packages;
3. **outer**: an installer `.exe`, i.e. an `.exe` whose stem equals a sibling
   `.msi` stem (the WiX Burn bundle `Vibecrafted_<...>-windows-x64.exe`).

Inside one class, names sort ordinally (locale independent).

## signtool invocation

```text
signtool.exe sign /sha1 <thumbprint> /fd sha256 /tr <timestamp-url> /td sha256 /v <file>
signtool.exe verify /pa /tw /v <file>
```

`signtool.exe` is taken from `VC_WIN_SIGNTOOL_PATH` or auto-discovered as the
newest `C:\Program Files (x86)\Windows Kits\10\bin\<version>\x64\signtool.exe`.

## Environment

| Variable                 | Used by | Meaning                                                                |
| ------------------------ | ------- | ---------------------------------------------------------------------- |
| `VC_WIN_CERT_THUMBPRINT` | both    | Required. SHA-1 thumbprint of the card certificate. No default.        |
| `VC_WIN_TIMESTAMP_URL`   | both    | RFC 3161 server. Default `http://time.certum.pl`.                      |
| `VC_WIN_SIGNTOOL_PATH`   | both    | Explicit `signtool.exe`. Default: Windows Kits auto-discovery.         |
| `VC_WIN_SIGN_HOST`       | wrapper | Default for `--ssh-host` (an SSH alias from your own `~/.ssh/config`). |

No host, IP, user name or PIN is stored in the repository. The PIN is never
passed through these tools; it is entered on the card host.

## Exit codes

| Code | Meaning                                                      |
| ---- | ------------------------------------------------------------ |
| 0    | Signed, verified, receipt written                            |
| 2    | Invalid input, mixed signed/unsigned input, missing tool     |
| 3    | `signtool sign` failed                                       |
| 4    | `signtool verify /pa` failed or local integrity check failed |
| 5    | Smartcard PIN prompt cancelled / no interactive session      |
| 6    | SSH / SCP transport failure                                  |

## Smartcard PIN and SSH troubleshooting

An OpenSSH session on Windows is non-interactive: it cannot display the
proCertum CardManager PIN dialog. `signtool` then fails with
`SCARD_W_CANCELLED_BY_USER` (`0x8010006E`), `0x80092006`, or "No certificates
were found that met all the given criteria". Both scripts map these to exit
code 5 and print the remedy:

1. Run the signer from an interactive console on the card host (card
   inserted, proCertum CardManager running, Smart Card service `SCardSvr`
   started): `python scripts/windows_signing.py --mode local ...` or
   `powershell -File scripts\sign-windows-release.ps1 -StagingDir <dir>`.
2. Or unlock the card in proCertum CardManager inside the logged-in desktop
   session and keep that session active, then retry `--mode ssh`.
3. Or move to a PKCS#11 signing path that accepts the PIN non-interactively.

"No certificates were found" can also mean the card is not inserted/readable
or `VC_WIN_CERT_THUMBPRINT` does not match the card certificate; check it with
`certutil -user -store My` on the card host.

## Known limits

- **Burn bundle engine (unverified).** The outer EXE is a WiX 3 Burn bundle.
  This flow signs the bundle file directly with `signtool`; whether that alone
  yields a bundle that installs cleanly, and whether the Burn engine it
  extracts at run time is signed, has not been verified. The WiX documentation
  describes a fuller chain: `insignia -ib` (detach engine), sign the engine,
  `insignia -ab` (reattach), then sign the bundle. That needs the WiX toolset
  on the signing host and is not implemented. Before the first signed
  publication, install and uninstall the signed EXE (and MSI) on a clean
  Windows machine.
- **MSI inside the bundle.** The MSI embedded in the Burn bundle is the CI
  copy and stays unsigned; only the standalone `.msi` asset is signed. Signing
  the embedded copy requires signing the MSI before `light` links the bundle.
- The build script's optional `VIBECRAFTED_WINDOWS_AUTHENTICODE_THUMBPRINT`
  hook (`scripts/build-windows-installers.ps1`) is a separate, in-build path
  for software certificates; the hardware card uses this operator flow.
