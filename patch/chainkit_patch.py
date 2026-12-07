#!/usr/bin/env python3
"""Build step: point Tonkeeper's ChainKit libraries at keeper.dropgrams.com.

ChainKit (com.tonapps.chainkit:*) is downloaded from GitHub Packages and has tonapi.io / multi.tonkeeper.com compiled in.
This downloads every ChainKit artifact of the version used by the app, rewrites those hosts inside the class files of the
ones that contain them, and publishes the patched modules into  <gradle-root>/mavenLocal/publish  which settings.gradle.kts
reads BEFORE GitHub Packages.

usage:  chainkit_patch.py <gradle-root>          env: GH_USER, GH_TOKEN (a token with read:packages)
"""
import base64, io, json, os, re, struct, sys, urllib.error, urllib.request, zipfile

API = os.environ.get("CHAINKIT_API_BASE", "https://api.github.com")
MAVEN = os.environ.get("CHAINKIT_MAVEN_BASE", "https://maven.pkg.github.com/tonkeeper/chainkit-publishing")
GROUP = "com.tonapps.chainkit"
NEW = os.environ.get("KEEPER_BASE", "https://keeper.dropgrams.com").encode()
R = [(b"https://multi.tonkeeper.com", NEW + b"/multi"), (b"https://tonapi.io", NEW)]


def patch_class(d):
    if b"multi.tonkeeper.com" not in d and b"tonapi.io" not in d:
        return d
    out = bytearray(d[:10]); count = struct.unpack(">H", d[8:10])[0]; i = 10; n = 1
    while n < count:
        tag = d[i]
        if tag == 1:
            ln = struct.unpack(">H", d[i + 1:i + 3])[0]; b = d[i + 3:i + 3 + ln]
            for a, c in R:
                b = b.replace(a, c)
            out += b"\x01" + struct.pack(">H", len(b)) + b; i += 3 + ln
        else:
            size = {3: 5, 4: 5, 9: 5, 10: 5, 11: 5, 12: 5, 17: 5, 18: 5, 15: 4, 16: 3, 7: 3, 8: 3, 19: 3, 20: 3, 5: 9, 6: 9}[tag]
            out += d[i:i + size]; i += size
            if tag in (5, 6):
                n += 1
        n += 1
    return bytes(out + d[i:])


def patch_jar(data):
    zin = zipfile.ZipFile(io.BytesIO(data)); buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for it in zin.infolist():
            b = zin.read(it.filename)
            z.writestr(it.filename, patch_class(b) if it.filename.endswith(".class") else b)
    return buf.getvalue()


def patch_aar(data):
    zin = zipfile.ZipFile(io.BytesIO(data)); buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for it in zin.infolist():
            b = zin.read(it.filename)
            z.writestr(it, patch_jar(b) if it.filename == "classes.jar" else b)
    return buf.getvalue()


def has_hosts(data):
    """does any class in this jar/aar still contain an original host?"""
    z = zipfile.ZipFile(io.BytesIO(data))
    jars = [(n, z.read(n)) for n in z.namelist() if n.endswith(".jar")]
    blobs = [data] if not jars else [b for _, b in jars]
    for blob in blobs:
        j = zipfile.ZipFile(io.BytesIO(blob))
        for n in j.namelist():
            if n.endswith(".class"):
                d = j.read(n)
                if b"tonapi.io" in d or b"multi.tonkeeper.com" in d:
                    return True
    return False


def http(url, user, token, accept=None):
    req = urllib.request.Request(url, headers={"Authorization": "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode(),
                                               "User-Agent": "dropkeeper-build", **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def list_artifacts(user, token, from_toml):
    names, page = set(), 1
    while True:
        try:
            data = json.loads(http(f"{API}/orgs/tonkeeper/packages?package_type=maven&per_page=100&page={page}", user, token,
                                   "application/vnd.github+json"))
        except Exception as e:
            print("  (package list unavailable:", e, ")")
            break
        for p in data:
            if p["name"].startswith(GROUP + "."):
                names.add(p["name"][len(GROUP) + 1:])
        if len(data) < 100:
            break
        page += 1
    return sorted(names | set(from_toml))


def main(root):
    user, token = os.environ["GH_USER"], os.environ["GH_TOKEN"]
    toml = open(os.path.join(root, "gradle/libs.versions.toml"), encoding="utf-8").read()
    ver = re.search(r'^chainkit\s*=\s*"([^"]+)"', toml, re.M).group(1)
    from_toml = re.findall(r'module\s*=\s*"' + re.escape(GROUP) + r':([^"]+)"', toml)
    arts = list_artifacts(user, token, from_toml + ["core-common", "core-net-node"])
    print(f"ChainKit {ver}: checking {len(arts)} artifacts")
    patched = []
    for a in arts:
        base = f"{MAVEN}/{GROUP.replace('.', '/')}/{a}/{ver}/{a}-{ver}"
        try:
            pom = http(base + ".pom", user, token)
        except urllib.error.HTTPError as e:
            print(f"  {a}: no pom ({e.code}), skipped")
            continue
        for ext, fn in (("aar", patch_aar), ("jar", patch_jar)):
            try:
                blob = http(f"{base}.{ext}", user, token)
            except urllib.error.HTTPError:
                continue
            if not has_hosts(blob):
                print(f"  {a}.{ext}: clean")
                break
            dst = os.path.join(root, "mavenLocal/publish", *GROUP.split("."), a, ver)
            os.makedirs(dst, exist_ok=True)
            open(f"{dst}/{a}-{ver}.pom", "wb").write(pom)
            open(f"{dst}/{a}-{ver}.{ext}", "wb").write(fn(blob))
            patched.append(f"{a}.{ext}")
            print(f"  {a}.{ext}: PATCHED -> {NEW.decode()}")
            break
    if not patched:
        sys.exit("no ChainKit artifact contained tonapi.io / multi.tonkeeper.com: nothing patched, stopping")
    print("patched:", ", ".join(patched))


if __name__ == "__main__":
    main(sys.argv[1])
