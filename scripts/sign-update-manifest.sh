#!/usr/bin/env bash
# Sign the download-site update manifest (releases.json) with RSA-PSS + SHA-256.
#
# The manifest is signed as raw bytes (never re-serialized) and the signature is
# written as a single line of Base64, verifiable by .NET with:
#   RSA.VerifyData(manifestBytes, signatureBytes,
#                  HashAlgorithmName.SHA256, RSASignaturePadding.Pss)
# PSS parameters: MGF1-SHA-256 and salt length = SHA-256 digest length (32 bytes).
#
# Usage: scripts/sign-update-manifest.sh <manifest> [signature-output]
#        scripts/sign-update-manifest.sh --key-file <pem> <manifest> [signature-output]
#
# Private key sources (first match wins):
#   --key-file <path> / UPDATE_MANIFEST_PRIVATE_KEY_FILE  (local use)
#   UPDATE_MANIFEST_PRIVATE_KEY                          (PEM content, CI secret)
#
# Never commit, print or publish the private key. Temporary key material lives
# in a 0700 temporary directory and is removed when the script exits.
set -Eeuo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/sign-update-manifest.sh [--key-file <pem>] <manifest> [signature-output]

Signs <manifest> raw bytes with RSA-PSS + SHA-256 and writes a single-line
Base64 signature (default output: <manifest>.sig).

Private key sources (first match wins):
  --key-file <path>             PEM private key file (or UPDATE_MANIFEST_PRIVATE_KEY_FILE)
  UPDATE_MANIFEST_PRIVATE_KEY   PEM content in the environment (CI secret)

Options:
  --key-file <path>   Read the private key from a file instead of the environment.
  -h, --help          Show this help.
EOF
}

key_file="${UPDATE_MANIFEST_PRIVATE_KEY_FILE:-}"
manifests=()
while (($#)); do
  case "$1" in
    --key-file)
      if (($# < 2)); then
        echo "error: --key-file requires a path" >&2
        exit 2
      fi
      key_file="$2"
      shift 2
      ;;
    --key-file=*)
      key_file="${1#--key-file=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      while (($#)); do
        manifests+=("$1")
        shift
      done
      ;;
    -*)
      echo "error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      manifests+=("$1")
      shift
      ;;
  esac
done

if ((${#manifests[@]} < 1 || ${#manifests[@]} > 2)); then
  usage >&2
  exit 2
fi
manifest="${manifests[0]}"
signature_out="${manifests[1]:-${manifest}.sig}"

if [[ ! -f "$manifest" ]]; then
  echo "error: manifest not found: $manifest" >&2
  exit 1
fi
if [[ ! -s "$manifest" ]]; then
  echo "error: manifest is empty: $manifest" >&2
  exit 1
fi
command -v openssl >/dev/null 2>&1 || { echo "error: openssl is required" >&2; exit 1; }
command -v base64 >/dev/null 2>&1 || { echo "error: base64 is required" >&2; exit 1; }

umask 077
tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/campusrelay-sign.XXXXXX")"
trap 'rm -rf -- "$tmp_dir"' EXIT
key_pem="$tmp_dir/private-key.pem"
pub_pem="$tmp_dir/public-key.pem"
sig_bin="$tmp_dir/signature.bin"
sig_b64="$tmp_dir/signature.b64"

if [[ -n "$key_file" ]]; then
  if [[ ! -f "$key_file" || ! -s "$key_file" ]]; then
    echo "error: private key file is missing or empty: $key_file" >&2
    exit 1
  fi
  cat -- "$key_file" > "$key_pem"
elif [[ -n "${UPDATE_MANIFEST_PRIVATE_KEY:-}" ]]; then
  printf '%s\n' "$UPDATE_MANIFEST_PRIVATE_KEY" | tr -d '\r' > "$key_pem"
else
  echo "error: no private key configured; set UPDATE_MANIFEST_PRIVATE_KEY or pass --key-file" >&2
  exit 1
fi

# Secrets are sometimes stored with literal "\n" escapes instead of real newlines.
key_content="$(cat -- "$key_pem")"
if [[ "$key_content" != *$'\n'* && "$key_content" == *'\n'* ]]; then
  key_content="${key_content//\\n/$'\n'}"
  printf '%s\n' "$key_content" > "$key_pem"
fi
if ! grep -q -- '-----BEGIN .*PRIVATE KEY-----' "$key_pem"; then
  echo "error: private key is not a PEM private key (PKCS#8 or PKCS#1)" >&2
  exit 1
fi

# Load the key and derive its public half for self-verification. Empty -passin
# plus </dev/null keeps openssl non-interactive (encrypted keys are rejected).
if ! openssl pkey -in "$key_pem" -passin pass: -pubout -out "$pub_pem" </dev/null >/dev/null 2>&1; then
  echo "error: unable to load private key (expected an unencrypted RSA PEM key)" >&2
  exit 1
fi
if ! openssl rsa -in "$key_pem" -passin pass: -check -noout </dev/null >/dev/null 2>&1; then
  echo "error: private key is not a valid RSA key" >&2
  exit 1
fi
key_bits="$(openssl pkey -in "$key_pem" -passin pass: -noout -text </dev/null 2>/dev/null | sed -n 's/^Private-Key: (\([0-9][0-9]*\) bit.*/\1/p' | head -n 1 || true)"
if [[ "$key_bits" =~ ^[0-9]+$ ]] && (( key_bits < 3072 )); then
  echo "error: RSA key is ${key_bits} bits; at least 3072 bits is required" >&2
  exit 1
fi

pss_opts=(-sha256 -sigopt rsa_padding_mode:pss -sigopt rsa_pss_saltlen:digest -sigopt rsa_mgf1_md:sha256)
if ! openssl dgst "${pss_opts[@]}" -sign "$key_pem" -passin pass: -out "$sig_bin" "$manifest" </dev/null >/dev/null 2>&1; then
  echo "error: openssl failed to sign the manifest" >&2
  exit 1
fi
if ! openssl dgst "${pss_opts[@]}" -verify "$pub_pem" -signature "$sig_bin" "$manifest" </dev/null >/dev/null 2>&1; then
  echo "error: self-verification of the generated signature failed" >&2
  exit 1
fi

base64 < "$sig_bin" | tr -d '\r\n' > "$sig_b64"
if [[ ! "$(cat -- "$sig_b64")" =~ ^[A-Za-z0-9+/]+={0,2}$ ]]; then
  echo "error: generated signature is not valid Base64" >&2
  exit 1
fi

out_dir="$(dirname -- "$signature_out")"
mkdir -p -- "$out_dir"
umask 022
cp -- "$sig_b64" "$signature_out"
chmod 0644 -- "$signature_out" 2>/dev/null || true
echo "signed ${manifest} -> ${signature_out} (RSA-PSS/SHA-256, saltlen=digest, $(wc -c < "$signature_out" | tr -d ' ') Base64 chars)"
