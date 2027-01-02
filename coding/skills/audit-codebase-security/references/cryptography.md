# Cryptography Review Reference

Rules for judging how a repository encrypts, signs, derives, stores, and transports
secrets: what good looks like, the failures reviewers miss, the patterns that are
findings once the evidence gate holds, and what evidence a crypto finding needs. IDs refer
to `vulnerability-taxonomy.md`; pick one per finding using its overlap table.

## Contents

- [Applicability](#applicability)
- [Recommendations](#recommendations)
  - [Primitives and libraries](#primitives-and-libraries)
  - [Nonces and IVs](#nonces-and-ivs)
  - [AEAD associated data and streaming](#aead-associated-data-and-streaming)
  - [Key hierarchy, rotation, and custody](#key-hierarchy-rotation-and-custody)
  - [Passwords and key derivation](#passwords-and-key-derivation)
  - [MACs, signatures, and canonical encoding](#macs-signatures-and-canonical-encoding)
  - [Transport and certificates](#transport-and-certificates)
  - [Browser and client-side crypto](#browser-and-client-side-crypto)
- [Gotchas](#gotchas)
- [No-nos](#no-nos)
- [How to verify](#how-to-verify)

## Applicability

Read this file whenever the audited code implements or configures cryptography:
encryption at rest or in transit, key wrapping or management, password storage,
MACs or signatures, security tokens, random identifiers, or TLS clients and servers.
Locate wrappers with harmless names (`seal`, `box`, `codec`, `envelope`, `vault`,
`signer`) first; a wrapper's defaults matter more than the library it calls.

## Recommendations

### Primitives and libraries

- Use a maintained high-level library (libsodium and bindings, Tink, the platform's
  AEAD API, the language's standard `crypto` package); hand-assembled primitives are
  where composition bugs live.
- Encrypt with an AEAD: XChaCha20-Poly1305, AES-256-GCM, ChaCha20-Poly1305, or a
  nonce-misuse-resistant mode (AES-GCM-SIV) when nonce uniqueness is hard to ensure.
- MAC with HMAC-SHA-256/512 or keyed BLAKE2; never `hash(secret || message)` over
  MD5, SHA-1, SHA-256, or SHA-512, which length extension forges.
- Prefer post-quantum algorithms where both sides support them: ML-KEM for key
  establishment, ML-DSA for signatures, SLH-DSA for long-lived signatures whose size
  and speed do not matter (it is not in CNSA 2.0).
- Otherwise use P-384, for ECDH and for ECDSA through a library that derives nonces
  safely (RFC 6979 or hedged), rather than Ed25519, X25519, or P-256; RSA only at 4096
  bits, with PSS for signatures and OAEP for encryption.
- Hash for integrity with SHA-256/SHA-512/SHA-3/BLAKE2; a hash is not a MAC.
- Derive subkeys from a high-entropy key with HKDF or a keyed-BLAKE2 KDF, each with a
  distinct context label, so one key never serves two purposes.
- Draw every key, nonce, salt, token, and challenge from the OS CSPRNG (`getrandom`,
  `secrets`, `crypto/rand`, `crypto.getRandomValues`, `randombytes_buf`).

### Nonces and IVs

- Never reuse a (key, nonce) pair: every stream-based mode then leaks the XOR of
  plaintexts; GCM also exposes the GHASH key (forgery under any nonce for that key),
  ChaCha20-Poly1305 the one-time Poly1305 key (forgery under the reused nonce).
- 96-bit random nonces (AES-GCM, ChaCha20-Poly1305) are safe for about 2^32 messages
  per key (NIST SP 800-38D for GCM; the same birthday math for ChaCha); past that,
  rotate the key or use counters.
- 192-bit random nonces (XChaCha20-Poly1305) have negligible collision probability at
  any realistic volume (about n²/2^193 after n messages), so random generation with
  no state is safe; this is the main reason to prefer XChaCha for stored data.
- Counter nonces need one writer per key, persistence across restarts, no reset on
  restore from backup, no sharing across replicas, and a rollover stop.
- CBC IVs must be unpredictable, not merely unique; CBC needs encrypt-then-MAC over
  IV and ciphertext, verified before unpadding; MAC-then-encrypt still leaks padding.
- AES-GCM caps one message at about 64 GiB under one nonce; chunk large objects.

### AEAD associated data and streaming

- An AEAD authenticates bytes, not meaning: a valid ciphertext moved to another row,
  tenant, slot, or position still opens unless its context is in the associated data.
- Bind into AD everything the reader trusts but does not decrypt: object or row ID,
  tenant, purpose or column, key version, format version and header bytes, and, for
  chunks, the chunk index plus a total count or last-chunk flag.
- Encode AD unambiguously (fixed-width integers, length-prefixed strings, a version
  label); the reader takes context (ID, tenant, purpose, expected key version) from
  trusted state, and envelope header bytes go into AD only as data being authenticated.
- Chunked data needs index binding to stop reorder and duplication, and a final-chunk
  marker or authenticated total to stop truncation; libsodium `secretstream` and
  STREAM provide both only if the reader requires the final tag, rejects end of input
  before it, and rejects data after it.
- Take the expected chunk count from trusted metadata, never from the number of chunks
  that happen to be present in storage.
- Wrapped keys need AD too: a DEK or KEK blob sealed under a shared key can be swapped
  into another tenant's row and still open if the wrap binds no tenant or version.

### Key hierarchy, rotation, and custody

- Use envelope encryption: a random DEK per object or record, wrapped by a KEK (per
  tenant or per domain), wrapped by a root key held in a KMS or HSM.
- Store the key version and wrap algorithm beside every ciphertext and wrapped key;
  rotate a KEK by re-wrapping DEKs and a root key by re-wrapping KEKs.
- Retire a key version only after a sweep proves nothing is still sealed under it;
  deleting an old root or KEK version while blobs reference it destroys that data.
- Treat a secret mixed into a data key (a pepper, a server secret) as a data-encryption
  key: losing or changing it makes data unreadable, so back it up and version it.
- Prefer remote operations (KMS decrypt/sign on request, which the provider also
  logs) to unwrapping a key into memory; an unwrapped root key stays in memory.
- Cache unwrapped keys with a short TTL, a size bound, and explicit cross-process
  eviction on rotate and revoke; key the cache on everything that identifies the key
  (tenant, version, store or database instance).
- Zeroize key buffers in native code; in garbage-collected runtimes it is best effort.

### Passwords and key derivation

- Hash passwords with Argon2id (OWASP minimums such as m=19 MiB t=2 or m=46 MiB t=1,
  p=1; RFC 9106 m=64 MiB t=3 p=4), scrypt (N=2^17, r=8, p=1), bcrypt (cost 10 or
  more, input at most 72 bytes), or PBKDF2 (600,000 iterations with HMAC-SHA-256,
  210,000 with HMAC-SHA-512).
- Use a unique random salt of 16 bytes or more per hash; add a pepper kept outside
  the database (HMAC the input or encrypt the hash) for defense in depth.
- Bound password length before hashing, and handle bcrypt's 72-byte truncation
  explicitly; a pre-hash must be base64-encoded (raw digests contain NUL bytes).
- Derive keys from passwords only through a memory-hard KDF; from high-entropy
  secrets, HKDF or a keyed hash is enough.
- Beyond the slow password hash itself, store no artifact that confirms a guess
  cheaply offline: a fast-hashed verifier, or a key wrap under a password-derived key
  whose successful unwrap confirms the guess. Mix a secret held outside the database
  into such a wrap key. An unpeppered hash with the parameters above is not a finding.
- An aPAKE such as OPAQUE (RFC 9807) keeps the password from the server and blocks
  precomputation, but a party holding both the server keys and the credential record
  can guess offline and impersonate the server to that client; seal the server keys
  under a root key not stored with the database.

### MACs, signatures, and canonical encoding

- Sign and verify exactly the same bytes: verify the received bytes, then parse them;
  do not parse, re-serialize, and verify the re-serialization.
- Make the signed encoding injective: length-prefix or TLV-encode every field; a
  separator join (`a|b|c`) lets one variable field borrow bytes from its neighbor.
- Put the scheme version, purpose label, and key ID inside the MAC input, not only in
  a prefix beside it; only then is dispatching verification on a stored tag safe.
- Cover every field the verifier trusts, including tenant, actor, timestamps, and the
  outcome; an unsigned neighbor column is an attacker-editable input.
- Separate keys by purpose: row MACs, checkpoint or chain signatures, session tokens,
  and encryption each get their own key, derived or provisioned independently.
- Do not reuse an encryption key for signatures: encryption keys rotate and are
  destroyed (crypto-shredding), while signatures must stay verifiable for the
  retention period.
- Use asymmetric signatures when verifiers are less trusted than the signer: anyone
  holding a symmetric MAC key can forge, so a shared HMAC proves nothing to its holder.
- Pin the algorithm and key on the verifier side; never take the algorithm or an
  unrestricted key reference from the token or header being verified.
- Compare MACs, tokens, and digests in constant time (`hmac.compare_digest`,
  `crypto/subtle.ConstantTimeCompare`, `crypto.timingSafeEqual`, `sodium_memcmp`).

### Transport and certificates

- Verify the certificate chain and the hostname on every TLS client, including
  internal service calls, database, queue, cache, KMS, and mail connections.
- Fail closed: a connection configured as secure that cannot negotiate TLS must error,
  not fall back to plaintext or to opportunistic STARTTLS that can be stripped.
- Parse security booleans strictly; at startup, check that flag, port, and scheme agree.
- Keep private keys readable only by the service identity that needs them; under
  user namespaces, check the mapped UID, not the host one.
- Pin minimum protocol versions (TLS 1.2 or later) and keep negotiation transcript-bound.
- Prefer TLS 1.3 with a hybrid key exchange: `SecP384r1MLKEM1024`, or `X25519MLKEM768`
  for browsers that do not offer it. Traffic recorded today under a classical exchange
  alone can be decrypted by a future quantum computer.

### Browser and client-side crypto

- End-to-end encryption in a web app is only as strong as code delivery: the server
  that serves the JavaScript can serve a version that exfiltrates the password or key
  (SRI covers third-party scripts only; native or extension clients narrow the gap).
- Any XSS on the origin can use, and usually read, key material in JS memory;
  non-extractable `CryptoKey` objects stop export but not use by injected script.
- Keep keys out of `localStorage`, URLs, query strings, and logs; a URL fragment is
  not sent to the server but is readable by scripts, extensions, and history.

## Gotchas

- Compress-then-encrypt leaks content through length when attacker-influenced bytes
  share a compression context with a secret and the attacker sees ciphertext sizes
  (CRIME, BREACH); it is acceptable only when the length observer already holds the
  plaintext or no attacker-influenced data is mixed in. Cap decompressed size either
  way.
- A legacy read path kept "for compatibility" keeps the old attack alive: accepting an
  unauthenticated-header format, an old wrap mode without AD, or an old MAC encoding
  reopens what the new format closed until every old blob is rewritten and the path
  is removed.
- Re-signing history under a new key or encoding launders any forgery already made;
  old records keep the old guarantee, and a scan can only flag where ambiguity
  existed, not prove tampering.
- Transparent legacy-plaintext migration (decrypt returns unprefixed values unchanged)
  leaves plaintext reachable until a sweep seals it; until then search, filter, sort,
  export, replicas, and backups expose it; sorting by a secret column is an oracle
  when the attacker can insert chosen values into the same ordered set.
- Seal legacy values in place with a compare-and-set (`UPDATE ... WHERE value = <read>`):
  a read-encrypt-write sweep can overwrite a concurrent change with a stale value.
- Detecting ciphertext by a text prefix (`enc:`) misclassifies a plaintext value that
  starts with the prefix; use a separate column or flag for the format marker.
- An encrypt helper that returns its input unchanged when the key is unset stores
  cleartext silently; missing key material must fail closed.
- Refuse to encrypt under a key that is missing, the wrong length, or all zero bytes;
  shared mutable key buffers wiped by one task while another still encrypts produce
  data sealed under zeros.
- A constant-time compare can throw on attacker-written input (Python
  `compare_digest` on non-ASCII or mixed `str`/`bytes`, Node `timingSafeEqual` on
  unequal lengths); a verifier that aborts on one poisoned item stops checking the rest.
- A verifier that trusts an anchor (chain head, checkpoint, manifest) without checking
  the anchor's own signature lets an attacker rewrite the anchor and the history.
- A symmetric MAC key shared by the request-serving process, workers, and verifiers
  makes a log tamper-evident against database writers only, not against anyone
  holding the application's secret.
- A process-global key cache keyed only by logical IDs can serve key material after
  the backing store is replaced or an ID is reused.
- Wrapped or KMS-held root keys give no protection if the plaintext copy is also in
  an environment variable, a mounted secrets file, or the process configuration; the
  environment usually cannot be scrubbed after start.
- Secrets leak through paths nobody reviews: connection URLs with embedded
  credentials logged at connect, command-line arguments (visible in `/proc`, written
  to `sudo` and shell logs), values rejected on a failure path, rendered config
  files with interpolated credentials, and backups or support bundles called redacted.
- Name-based redaction (`*_PASSWORD`, `*_SECRET`) misses credentials whose names do
  not say so: webhook URLs with embedded tokens, auth headers, DSNs, signed URLs.
- Reusable secrets in URLs (passwords, API keys, session tokens) reach proxy logs,
  referrers, and history; carry them in a header or body. A capability link is fine
  when high-entropy, scoped, expiring, and sent with `Referrer-Policy: no-referrer`.

## No-nos

Findings once the evidence gate in [How to verify](#how-to-verify) holds. Where the
defect sits in deployment configuration or a build pipeline rather than code, use the
OPS ID (overlap rule 3): OPS-06 transport and TLS settings, OPS-10 artifact integrity,
OPS-11 build secrets, OPS-03 install-time defaults.

| Pattern | ID |
|---|---|
| `Math.random`, `math/rand`, `random`, `rand()`, time- or PID-seeded PRNG for keys, nonces, or salts | CRYPTO-06 |
| The same for session, reset, or login tokens | AUTHN-11 |
| Predictable share codes, invite IDs, or challenges (counters, timestamps, UUIDv1/v6, UUIDv7 whose random field is a counter or non-CSPRNG) | CRYPTO-07 |
| Constant, zero, counter-reset, or per-restart nonce under a reused key; random 96-bit nonces where repository evidence shows volume per key near 2^32 | CRYPTO-08 |
| ECB; DES, 3DES, RC4; MD5 or SHA-1 where collision resistance is relied on; unauthenticated CBC/CTR for data an attacker can modify; RSA PKCS#1 v1.5 encryption; `hash(secret \|\| msg)` over a length-extendable hash | CRYPTO-02 |
| Passwords stored with a fast hash, no salt, a shared salt, reversible encryption, or a work factor far below the recommendations above | CRYPTO-03 |
| RSA or finite-field DH under 2048 bits, curves under about 128-bit security (P-192, secp160), truncated keys | CRYPTO-04 |
| Cryptographic key, pepper, or signing secret in source, images, shipped examples, or derived from constants | CRYPTO-05 |
| Passwords or tokens the code accepts, embedded in source or artifacts | AUTHN-05 |
| Other embedded secrets, such as outbound third-party API keys | DATA-08 |
| TLS verification disabled in code (`verify=False`, `InsecureSkipVerify`, `rejectUnauthorized: false`, `CERT_NONE`, accept-all callbacks) or hostname check off | CRYPTO-09 |
| Plaintext connection carrying credentials or sensitive data from code, including a "secure" setting the code silently resolves to off | CRYPTO-01 |
| Decrypting, decompressing, parsing, or acting on data before its MAC, tag, or signature is verified; verify result ignored; algorithm or key taken from the signed object | CRYPTO-10 |
| The same for authentication tokens and assertions (JWT `alg: none`, HS/RS confusion, unverified decode) | AUTHN-12 |
| MAC or signature input built by separator join or re-serialization, or omitting a trusted field | CRYPTO-10 |
| Updates, plugins, or downloads executed without a verified signature or pinned hash | CRYPTO-11 |
| Ciphertext or stored-format header whose algorithm or version is outside the AD/MAC, or a reader that falls back to an older unauthenticated format | CRYPTO-12 |
| AEAD with no context in AD (ciphertexts or wrapped keys swappable across rows, tenants, or slots); chunks without index or final-chunk binding | CRYPTO-15 |
| Home-made protocol, KDF, or padding; one key for encryption and MAC or for two purposes without domain separation (CRYPTO-08 is for nonce reuse under one key) | CRYPTO-15 |
| Dropping a key version still referenced by ciphertexts; plaintext root key shipped beside its wrapped form; no way to rotate or revoke a key | CRYPTO-13 |
| Secret key material readable by other users or services | FILE-09 for modes set by code, OPS-05 for deployment |
| `==`, `memcmp`, `strcmp`, or early-exit loop comparing a MAC, token, or digest (usually Low when the compared value is a salted slow hash) | CRYPTO-14 |
| Compression before encryption over attacker-influenced data mixed with secrets, with lengths visible to the attacker | CRYPTO-14 |
| OIDC/OAuth `nonce`, `state`, or PKCE check missing or switchable off by the peer | SESS-06 |
| Session or security tokens in logs, errors, URLs, command lines, or browser storage | SESS-04 |
| Passwords or other credentials the system accepts, in logs, URLs, process arguments, or weakly protected stores | AUTHN-10 |
| Keys and other secrets written to logs | DATA-02 |
| The same in error responses, stack traces, or debug and config-dump endpoints | DATA-03 |
| The same in URLs or query strings | DATA-06 |
| Secrets stored in plaintext columns, local storage, or config files where the design says sealed | DATA-05 |
| Secrets in backups, exports, temp files, or rendered artifacts outside their protection | DATA-07 |
| Plaintext legacy secrets reachable through search, sort, filter, or export | DATA-01 |
| Key material left in reused native buffers or pools crossing a privilege boundary | DATA-09 |

## How to verify

A crypto finding passes the same evidence gate as any other (SKILL.md and
`audit-methodology.md`): attacker-controlled input, reachable path, missing or
bypassable defense, concrete impact, exact locations.

- **Source.** Name what the attacker controls: ciphertext or envelope bytes, a header
  or version field, a stored row (database or object-store write access), a token,
  a network position, a chosen plaintext, or timing observations.
- **Path.** Show the weak operation runs in the production configuration: the
  call site, the wrapper defaults, the setting that selects it, and that no later
  layer (a library default, a verifying reader) closes it.
- **Impact.** State the cryptographic consequence: plaintext recovery, forgery,
  key recovery, offline password guessing, downgrade, cross-tenant key or ciphertext
  swap, or replay; then the security impact it enables.
- **Preconditions.** Database or storage write access, a compromised process, a
  network position, or message volume are preconditions; name them and let them
  set severity, not suppress the finding.

Provable from source alone (High confidence when the path is shown):

- a non-CSPRNG, constant, or reused nonce, key, or salt on a reachable path;
- disabled certificate or hostname verification in a code path production uses;
- a fast or unsalted password hash, or parameters far below the recommendations;
- a non-injective MAC input: give two different field tuples with the same encoding;
- a missing AD field: name the two contexts between which a ciphertext moves intact;
- parse, decompress, or decrypt before verification, or a verify result discarded;
- an accepted unauthenticated header or legacy format;
- a secret written to a log, error, URL, backup, or command line.

Not provable locally. Protocol-level security of a composition needs a model or a
published proof, and many cryptographic-protocol bugs cannot be proved locally: record
it as an investigation item. For the rest, record an investigation item or limitation,
or a Medium-confidence finding when every gate part is in the repository and only the
one named deployment or runtime fact is assumed:

- exploitability of a timing side channel over a network (the non-constant-time
  pattern is provable; remote measurability is not);
- 96-bit random nonce collisions, which need evidence of per-key message volume;
- KMS, HSM, key-policy, and secret-store configuration outside the repository;
- whether an old key version is still referenced, or a legacy plaintext still stored;
- whether a deployment sets the insecure option the code allows.

Do not report:

- MD5 or SHA-1 used for checksums, cache keys, or ETags where no one relies on
  collision resistance against an attacker; HMAC-SHA-1 (for example TOTP) or RSA
  PKCS#1 v1.5 signatures, which are not broken;
- random 96-bit nonces with no evidence of volume near the bound;
- missing zeroization in a garbage-collected runtime;
- AES-128 as "weak", or a library's safe default restated as a recommendation;
- Ed25519, X25519, P-256, RSA from 2048 bits, or the absence of post-quantum algorithms
  as a vulnerability: they are not broken, and the preferences above are for new code.
  Where the data must stay secret for many years, record an investigation item;
- compression where the party that sees lengths already holds the plaintext;
- a symmetric MAC where every key holder is equally trusted;
- a crypto import or algorithm name with no reachable security use.

Validation steps to propose: tests that assert distinct nonces across two
encryptions, fail when a ciphertext moves between contexts, build the colliding MAC
inputs, or truncate and reorder chunks. Running them, or any project code, needs
explicit user authorization and never happens on an untrusted repository. Send every
High or Critical crypto finding to the fresh-context refuter like any other.
