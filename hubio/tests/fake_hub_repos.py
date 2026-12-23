"""A made-up Hugging Face for pushes (card P5-3a): the calls the pinned `huggingface_hub` makes to create a dataset
repository, upload, commit and tag, as a transport for httpx2. The library itself runs unchanged, behind the egress
guard. LFS uploads go to a made-up storage address, as the real ones go to Amazon S3.

Used by `test_export_push.py` and by the worker of the round trip test (`fake_hub_worker.py`), so it must not import
`conftest` (which blocks the network on import).
"""

import base64
import hashlib
import json

import httpx2

STORAGE = "s3.us-east-1.amazonaws.com"
#: what a new dataset repository of the Hub holds
GITATTRIBUTES = b"*.parquet filter=lfs diff=lfs merge=lfs -text\n"


class Repo:
    def __init__(self, repo_id, private=True, gated=False, files=None, license=None):
        self.id, self.private, self.gated = repo_id, private, gated
        self.license = license
        self.files = {".gitattributes": GITATTRIBUTES}
        self.commits, self.tags = [], {}
        self.commit("initial commit")
        if files:
            self.files.update(files)
            self.commit("someone's files")

    def commit(self, title):
        self.sha = hashlib.sha1(f"{self.id} {len(self.commits)} {title}".encode()).hexdigest()
        self.commits.insert(0, {"id": self.sha, "title": title, "message": "", "authors": [],
                                "date": "2026-12-23T00:00:00.000Z"})

    def data_files(self):
        return sorted(path for path in self.files if path.startswith("data/"))


def _lfs(path, size):
    return path.endswith(".parquet") or size > 10 * 1024**2


def _sibling(path, data):
    entry = {"rfilename": path, "size": len(data),
             "blobId": hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()}
    if _lfs(path, len(data)):
        entry["lfs"] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "pointerSize": 130}
    return entry


def _json(body, status=200, headers=None):
    return httpx2.Response(status, headers={"content-type": "application/json", **(headers or {})},
                           content=json.dumps(body).encode())


class FakeHubRepos:
    """`hooks[name]` runs before the call of that name is answered; what it returns (when not None) is the answer."""

    def __init__(self, token, repos=()):
        self.token = token
        self.repos = {repo.id.lower(): repo for repo in repos}
        #: what was uploaded to storage, by sha256
        self.storage = {}
        self.requests, self.calls, self.hooks = [], [], {}
        #: the bodies of the settings calls; a push may only gate, so visibility is refused unless a test publishes
        self.settings, self.allow_visibility = [], False
        self.transport = httpx2.MockTransport(self.handle)

    def repo(self, repo_id):
        return self.repos.get(repo_id.lower())

    def made(self, name):
        """How often a call was made."""
        return self.calls.count(name)

    def handle(self, request):
        self.requests.append(request)
        request.read()
        name, answer = self._route(request)
        self.calls.append(name)
        hook = self.hooks.get(name)
        if hook:
            response = hook(request)
            if response is not None:
                return response
        return answer()

    def _route(self, request):
        host, path, method = request.url.host, request.url.path, request.method
        if host == STORAGE:
            assert method == "PUT", method
            return "upload", lambda: self._upload(request)
        assert host == "huggingface.co", host
        if "authorization" not in request.headers and method == "GET" and path.startswith("/api/datasets/"):
            # without a token only public repositories show, as the sources of an export are looked at
            return "public_info", lambda: self._public_info(path[len("/api/datasets/"):])
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return "unauthorised", lambda: _json({"error": "Invalid credentials in Authorization header"}, 401)
        if path == "/api/repos/create":
            return "create", lambda: self._create(request)
        if path == "/api/validate-yaml":
            return "yaml", lambda: _json({"warnings": [], "errors": []})
        parts = path.strip("/").split("/")
        if parts[0] == "datasets" and ".git/info/lfs/" in path:
            repo_id = "/".join(parts[1:3])[: -len(".git")]
            if path.endswith("/batch"):
                return "batch", lambda: self._batch(request, repo_id)
            return "verify", lambda: _json({})
        assert parts[:2] == ["api", "datasets"], path
        repo_id, rest = "/".join(parts[2:4]), parts[4:]
        if not rest:
            return "info", lambda: self._info(repo_id)
        calls = {"settings": self._settings, "refs": self._refs, "commits": self._commits, "preupload": self._preupload,
                 "commit": self._commit, "tag": self._tag}
        return rest[0], lambda: self._on(repo_id, request, calls[rest[0]])

    def _on(self, repo_id, request, call):
        repo = self.repo(repo_id)
        return call(repo, request) if repo else self._missing()

    @staticmethod
    def _missing():
        return _json({"error": "Repository not found"}, 404, {"x-error-code": "RepoNotFound"})

    def _create(self, request):
        body = json.loads(request.content)
        repo_id = f"{body['organization']}/{body['name']}"
        assert body["type"] == "dataset", body
        if self.repo(repo_id):
            return _json({"error": "You already created this dataset repo"}, 409)
        self.repos[repo_id.lower()] = Repo(repo_id, private=body.get("visibility") == "private")
        return _json({"url": f"https://huggingface.co/datasets/{repo_id}"})

    def _info(self, repo_id):
        repo = self.repo(repo_id)
        if repo is None:
            return self._missing()
        return _json({"id": repo.id, "sha": repo.sha, "private": repo.private, "gated": repo.gated, "disabled": False,
                      "siblings": [_sibling(path, data) for path, data in sorted(repo.files.items())]})

    def _public_info(self, repo_id):
        repo = self.repo(repo_id)
        if repo is None or repo.private:  # the Hub does not say which
            return _json({"error": "Invalid username or password."}, 401)
        card = {} if repo.license is None else {"cardData": {"license": repo.license}}
        return _json({"id": repo.id, "sha": repo.sha, "private": False, "gated": repo.gated, **card})

    def _settings(self, repo, request):
        body = json.loads(request.content)
        assert len(body) == 1 and set(body) <= {"gated", "visibility"}, body
        self.settings.append(body)
        if "gated" in body:
            repo.gated = body["gated"]
        else:
            assert self.allow_visibility, "a push never changes the visibility"
            repo.private = {"private": True, "public": False}[body["visibility"]]
        return _json({})

    def _refs(self, repo, request):
        return _json({"branches": [], "converts": [], "tags": [
            {"name": name, "ref": f"refs/tags/{name}", "targetCommit": sha} for name, sha in repo.tags.items()
        ]})

    def _commits(self, repo, request):
        return _json(repo.commits)

    def _preupload(self, repo, request):
        files = []
        for entry in json.loads(request.content)["files"]:
            path = entry["path"]
            answer = {"path": path, "uploadMode": "lfs" if _lfs(path, entry["size"]) else "regular",
                      "shouldIgnore": False}
            if path in repo.files:
                sibling = _sibling(path, repo.files[path])
                answer["oid"] = sibling["lfs"]["sha256"] if "lfs" in sibling else sibling["blobId"]
            files.append(answer)
        return _json({"files": files})

    def _batch(self, request, repo_id):
        objects = []
        for entry in json.loads(request.content)["objects"]:
            answer = dict(entry)
            if entry["oid"] not in self.storage:
                href = f"https://{STORAGE}/lfs.huggingface.co/{entry['oid']}?X-Amz-Signature=signed-secret"
                verify = f"https://huggingface.co/datasets/{repo_id}.git/info/lfs/objects/verify"
                answer["actions"] = {"upload": {"href": href}, "verify": {"href": verify}}
            objects.append(answer)
        return _json({"transfer": "basic", "objects": objects})

    def _upload(self, request):
        data = request.content
        self.storage[hashlib.sha256(data).hexdigest()] = data
        return httpx2.Response(200)

    def _commit(self, repo, request):
        lines = [json.loads(line) for line in request.content.splitlines() if line]
        header = lines[0]["value"]
        if header.get("parentCommit") not in (None, repo.sha):
            return _json({"error": "A commit has happened since. Please refresh and try again."}, 412)
        files = dict(repo.files)
        for line in lines[1:]:
            kind, value = line["key"], line["value"]
            if kind == "file":
                files[value["path"]] = base64.b64decode(value["content"])
            elif kind == "lfsFile":
                if value["oid"] not in self.storage:
                    return _json({"error": "LFS pointer pointed to a file that does not exist"}, 400)
                files[value["path"]] = self.storage[value["oid"]]
            else:
                assert kind == "deletedFile", kind
                del files[value["path"]]
        repo.files = files
        repo.commit(header["summary"])
        return _json({"commitOid": repo.sha, "commitUrl": f"https://huggingface.co/datasets/{repo.id}/commit/{repo.sha}"})

    def _tag(self, repo, request):
        name = json.loads(request.content)["tag"]
        if name in repo.tags:
            return _json({"error": "Tag reference exists already"}, 409)
        repo.tags[name] = repo.sha if request.url.path.endswith("/main") else request.url.path.rsplit("/", 1)[1]
        return _json({})
