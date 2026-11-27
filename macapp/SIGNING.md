# The signing certificate, and how to back it up

Every release is signed with the self-signed certificate **"Mattdaemon Local
Signing"** that `make-signing-cert.sh` put in the login keychain of the release
Mac. It is the single most important file in this project:

- The in-app updater installs an update only when it is signed by **the same
  certificate** as the copy already installed (`updater.py`, the designated
  requirement pins `certificate leaf = H"<sha1 of the cert>"`).
- macOS remembers privacy grants (Documents, Desktop, Full Disk Access) per
  bundle id plus certificate.

So if the key is lost (a new Mac, a wiped or reset login keychain) or the
certificate is made again, **every installed copy refuses every future update**
("not signed by the same certificate") and has to be reinstalled by hand, and
every privacy grant is asked for again. A new certificate made with the same
name does not help: the pin is the certificate's hash, not its name.

The only protection is a backup of the key and certificate, made once and kept
somewhere safe. Nothing in this repo makes or reads that backup for you, on
purpose: the key never goes into git, into the app, or into a script's temp
folder.

## Checklist: make the .p12 backup (about 10 minutes, once)

This is yours to do; no script does it, and the key never goes into git, the
app, a synced folder or a chat. Tick each line:

- [ ] **1. Find the fingerprint the installed app trusts.** In Terminal:
      `codesign -d -r- ~/Applications/Mattdaemon.app 2>&1 | grep -o 'certificate leaf = H"[0-9a-f]*"'`
      Write the 40 characters down (paper, or the password manager entry from step 4).
- [ ] **2. Check the key is on this Mac.**
      `security find-identity -v -p codesigning | grep "Mattdaemon Local Signing"`
      The 40 characters it prints are the same as step 1, only in CAPITALS
      (`security` prints upper case, `codesign` lower case; compare by eye, or
      with `tr a-f A-F`).
- [ ] **3. Have somewhere safe ready**: an encrypted USB stick or an encrypted
      disk image, NOT a folder under iCloud, Dropbox, Documents or this repo.
- [ ] **4. Make a long, unique password** in the password manager, in an
      entry called "Mattdaemon Local Signing .p12".
- [ ] **5. Export.** Keychain Access > *login* > *My Certificates* > expand
      **Mattdaemon Local Signing** (the private key must be under it) > select
      it > *File > Export Items...* > format **Personal Information Exchange
      (.p12)** > save as `Mattdaemon-Local-Signing.p12` on the safe place from
      step 3 > type the password from step 4 > allow with your login password.
- [ ] **6. Check the file** (it asks for the .p12 password):
      `openssl pkcs12 -in /Volumes/<stick>/Mattdaemon-Local-Signing.p12 -nokeys | openssl x509 -noout -subject -enddate -fingerprint -sha1`
      The subject must say `Mattdaemon Local Signing`, and the fingerprint
      (with colons, in capitals) must be the 40 characters from step 1. The
      macOS `openssl` needs no `-legacy` (see "Check the backup" below).
- [ ] **7. Make the second copy**: attach the .p12 to the password manager
      entry from step 4 (or SOPS-encrypt it with the age key), so a lost stick
      is not a lost key.
- [ ] **8. Note the date** of the backup in the password manager entry.

Done means: two copies, in two places, both checked in step 6, and the
password stored apart from the stick.

## Check what is there (read-only)

```bash
security find-identity -v -p codesigning | grep "Mattdaemon Local Signing"
# the fingerprint the installed apps are pinned to:
codesign -d -r- ~/Applications/Mattdaemon.app 2>&1 | grep -o 'certificate leaf = H"[0-9a-f]*"'
```

The 40 hex characters in the second line must match the SHA-1 fingerprint the
first line prints. Write that fingerprint down next to the backup.

## Make the backup (once)

1. Open **Keychain Access**, choose the *login* keychain, category *My
   Certificates*.
2. Select **Mattdaemon Local Signing** (expand it: the private key must be
   under it; a certificate without its key is useless as a backup).
3. *File > Export Items...*, format **Personal Information Exchange (.p12)**,
   save it as `Mattdaemon-Local-Signing.p12` outside any synced or git folder
   (for example a new folder on an encrypted USB stick).
4. Give it a **long, unique password** when asked, and store that password in
   the password manager, under the same name. macOS will then ask for the login
   password to allow the export.

From the terminal the same export is (it prompts for the .p12 password; do
not pass it on the command line, where it would end up in the shell history):

```bash
security export -k ~/Library/Keychains/login.keychain-db -t identities \
    -f pkcs12 -o /Volumes/<your-usb>/Mattdaemon-Local-Signing.p12
```

`-t identities` exports every identity in the keychain, so check the result
(next section) and prefer the Keychain Access route when there are others.

## Check the backup

```bash
openssl pkcs12 -in Mattdaemon-Local-Signing.p12 -nokeys -legacy \
    | openssl x509 -noout -subject -enddate -fingerprint -sha1
```

The subject must be `CN=Mattdaemon Local Signing`, and the SHA-1 fingerprint
must be the one the installed apps are pinned to (see above). Drop `-legacy`
if your openssl does not know it (it is only needed for the older .p12
ciphers macOS writes).

## Where to keep it

Two copies, in two places, neither of them this repo or a folder iCloud or
another sync touches unencrypted:

- the .p12 on an encrypted USB stick or disk image kept at home, and
- the .p12 as an attachment in the password manager (or SOPS-encrypted with the
  age key, the same way the other secrets are kept), with its password stored
  separately from the file.

## Restore it (new Mac, lost keychain)

```bash
security import Mattdaemon-Local-Signing.p12 -k ~/Library/Keychains/login.keychain-db \
    -T /usr/bin/codesign -T /usr/bin/security
security find-identity -v -p codesigning | grep "Mattdaemon Local Signing"
```

There is no need to run `make-signing-cert.sh` after this. Build with `macapp/build.sh`, and confirm with
`codesign -d -r- macapp/build/Mattdaemon.app` that the `certificate leaf` hash
is the old one before any release.

## The certificate's lifetime

It is valid for 10 years from when it was made (the current one until
2036-08-21). Well before then, a successor has to be shipped: a release signed
with the old certificate whose updater also accepts the new one. That needs a
code change in `updater.py` (an allow-list of leaf hashes) and has to go out
while the old certificate still works; plan it, it cannot be fixed afterwards.
