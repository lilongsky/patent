import hashlib
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

import httpx

from patent_review import public_doi


class _BytesStream(httpx.SyncByteStream):
    def __init__(self, chunks, error=None):
        self.chunks = chunks
        self.error = error
        self.closed = False

    def __iter__(self):
        yield from self.chunks
        if self.error is not None:
            raise self.error

    def close(self):
        self.closed = True


class _FakeResponse:
    def __init__(self, status, headers, body):
        self.status = status
        self._headers = list(headers.items())
        self._body = body

    def getheaders(self):
        return self._headers

    def read(self, amount=-1):
        if amount < 0:
            body, self._body = self._body, b""
            return body
        body, self._body = self._body[:amount], self._body[amount:]
        return body

    def close(self):
        return None


class _FakeConnection:
    def __init__(self, response):
        self.response = response
        self.request_target = None
        self.closed = False

    def request(self, method, target, headers=None):
        self.request_target = (method, target, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class PublicDoiContractTest(unittest.TestCase):
    doi = "10.1000/example"

    def _request(self, root):
        info = Path(root).stat()
        return {
            "doi": self.doi,
            "download_root": str(root),
            "expected_root_dev": info.st_dev,
            "expected_root_ino": info.st_ino,
        }

    def _run_mock(self, handler, *, root=None):
        transport = httpx.MockTransport(handler)
        with mock.patch.object(public_doi, "_PinnedTransport", return_value=transport):
            with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
                root = Path(directory) if root is None else root
                result = public_doi.PublicDoiClient().fetch_source(self._request(root))
                payload = (
                    Path(result["file_path"]).read_bytes()
                    if result.get("status") == "success" else None
                )
                return result, root, payload

    @staticmethod
    def _metadata(pdf_url="https://example.com/paper.pdf"):
        return {
            "doi": "https://doi.org/10.1000/example",
            "title": "Example paper",
            "publication_year": 2020,
            "authorships": [],
            "best_oa_location": {"pdf_url": pdf_url},
        }

    def test_exact_doi_lookup_returns_only_attempt_local_pdf(self):
        seen = []

        def handler(request):
            seen.append(request)
            if request.url.host == "api.openalex.org":
                self.assertNotIn("?", str(request.url))
                self.assertIn(
                    "/works/https://doi.org/10.1000/example",
                    unquote(str(request.url)),
                )
                return httpx.Response(200, json=self._metadata(), request=request)
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"%PDF-1.7\nexample",
                request=request,
            )

        result, root, payload = self._run_mock(handler)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["doi"], self.doi)
        self.assertNotIn("pdf_url", result)
        candidate = Path(result["file_path"])
        self.assertTrue(candidate.is_relative_to(root))
        self.assertTrue(payload.startswith(b"%PDF-"))
        self.assertEqual(len(seen), 2)
        self.assertEqual(result["content_size"], len(payload))
        self.assertEqual(result["content_sha256"], hashlib.sha256(payload).hexdigest())

    def test_different_doi_is_fatal_and_does_not_download(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={
                **self._metadata(),
                "doi": "https://doi.org/10.1000/different",
            }, request=request)

        result, _root, _payload = self._run_mock(handler)
        self.assertEqual(result, {
            "status": "failed",
            "error_class": "public_doi_identity_mismatch",
        })
        self.assertEqual(len(calls), 1)

    def test_unsafe_url_and_non_pdf_are_fail_closed(self):
        cases = (
            ("https://127.0.0.1/paper.pdf", "public_doi_unsafe_url"),
            ("https://example.com/paper", "public_doi_content_type_mismatch"),
        )
        for pdf_url, error_class in cases:
            with self.subTest(pdf_url=pdf_url):
                def handler(request, pdf_url=pdf_url):
                    if request.url.host == "api.openalex.org":
                        return httpx.Response(
                            200, json=self._metadata(pdf_url), request=request
                        )
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/html"},
                        content=b"<html>",
                        request=request,
                    )

                result, _root, _payload = self._run_mock(handler)
                self.assertEqual(result, {
                    "status": "failed",
                    "error_class": error_class,
                })

    def test_cross_host_api_and_pdf_redirects_fail_closed(self):
        def api_redirect(request):
            return httpx.Response(
                302,
                headers={"location": "https://other.example/works"},
                request=request,
            )

        result, _root, _payload = self._run_mock(api_redirect)
        self.assertEqual(result["error_class"], "public_doi_unsafe_url")

        def pdf_redirect(request):
            if request.url.host == "api.openalex.org":
                return httpx.Response(200, json=self._metadata(), request=request)
            return httpx.Response(
                302,
                headers={"location": "https://other.example/paper.pdf"},
                request=request,
            )

        result, _root, _payload = self._run_mock(pdf_redirect)
        self.assertEqual(result["error_class"], "public_doi_unsafe_url")

    def test_magic_mismatch_and_http_technical_errors_are_classified(self):
        def bad_magic(request):
            if request.url.host == "api.openalex.org":
                return httpx.Response(200, json=self._metadata(), request=request)
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"not a pdf",
                request=request,
            )

        result, _root, _payload = self._run_mock(bad_magic)
        self.assertEqual(result["error_class"], "public_doi_pdf_magic_mismatch")

        for status, error_class in ((404, "public_doi_unavailable"), (429, "public_doi_http_429"), (503, "public_doi_http_5xx")):
            def technical(request, status=status):
                return httpx.Response(status, request=request)

            result, _root, _payload = self._run_mock(technical)
            self.assertEqual(result["error_class"], error_class)

    def test_metadata_has_hard_stream_limit_without_content_length(self):
        body = b"{" + b"x" * (public_doi.PUBLIC_DOI_MAX_JSON_BYTES + 1)

        def handler(request):
            stream = _BytesStream([body])
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=stream,
                request=request,
            )

        result, root, _payload = self._run_mock(handler)
        self.assertEqual(result["error_class"], "public_doi_response_too_large")
        self.assertFalse((root / "public-doi.pdf").exists())

    def test_metadata_declared_small_but_stream_is_oversize(self):
        body = b"{" + b"x" * (public_doi.PUBLIC_DOI_MAX_JSON_BYTES + 1)

        def handler(request):
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-length": "1",
                },
                stream=_BytesStream([body]),
                request=request,
            )

        result, _root, _payload = self._run_mock(handler)
        self.assertEqual(result["error_class"], "public_doi_response_too_large")

    def test_metadata_partial_stream_and_timeout_are_fixed_and_closed(self):
        streams = []

        def partial(request):
            stream = _BytesStream([b"{\"doi\":"], httpx.ReadError("partial"))
            streams.append(stream)
            return httpx.Response(200, stream=stream, request=request)

        result, _root, _payload = self._run_mock(partial)
        self.assertEqual(result["error_class"], "public_doi_http_error")
        self.assertTrue(streams[0].closed)

        def timed_out(request):
            stream = _BytesStream([], httpx.ReadTimeout("timeout"))
            streams.append(stream)
            return httpx.Response(200, stream=stream, request=request)

        result, _root, _payload = self._run_mock(timed_out)
        self.assertEqual(result["error_class"], "public_doi_timeout")
        self.assertTrue(streams[1].closed)

    def test_resolver_rejects_private_ipv4_ipv6_before_connection(self):
        attempts = []

        def resolver(host, port, **_kwargs):
            attempts.append(host)
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
            ]

        def connection(*_args):
            raise AssertionError("private DNS candidate reached connection")

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            result = public_doi.PublicDoiClient(
                resolver=resolver, connection_factory=connection
            ).fetch_source(self._request(directory))
        self.assertEqual(result, {
            "status": "failed", "error_class": "public_doi_unsafe_url",
        })
        self.assertEqual(attempts, ["api.openalex.org"])

    def test_dns_rebind_re_resolves_and_rejects_second_private_answer(self):
        counts = {}
        connections = []
        metadata = json.dumps(self._metadata("https://api.openalex.org/paper.pdf")).encode()

        def resolver(host, port, **_kwargs):
            counts[host] = counts.get(host, 0) + 1
            ip = "8.8.8.8" if counts[host] == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        def factory(host, _port, _endpoint, _timeout):
            connections.append(host)
            return _FakeConnection(_FakeResponse(
                200,
                {"content-type": "application/json"},
                metadata,
            ))

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            result = public_doi.PublicDoiClient(
                resolver=resolver, connection_factory=factory
            ).fetch_source(self._request(directory))
        self.assertEqual(result["error_class"], "public_doi_unsafe_url")
        self.assertEqual(counts["api.openalex.org"], 2)
        self.assertEqual(connections, ["api.openalex.org"])

    def test_pinned_transport_normal_success_uses_verified_host_and_sockaddr(self):
        calls = []
        metadata = json.dumps(self._metadata(
            "https://origin.example/paper.pdf"
        )).encode()

        def resolver(host, port, **_kwargs):
            calls.append(("resolve", host))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

        def factory(host, _port, endpoint, _timeout):
            calls.append(("connect", host, endpoint[1][0]))
            if host == "api.openalex.org":
                return _FakeConnection(_FakeResponse(
                    200, {"content-type": "application/json"}, metadata
                ))
            return _FakeConnection(_FakeResponse(
                200, {"content-type": "application/pdf"}, b"%PDF-1.7\nbody"
            ))

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            result = public_doi.PublicDoiClient(
                resolver=resolver, connection_factory=factory
            ).fetch_source(self._request(directory))
        self.assertEqual(result["status"], "success")
        self.assertEqual(calls, [
            ("resolve", "api.openalex.org"),
            ("connect", "api.openalex.org", "8.8.8.8"),
            ("resolve", "origin.example"),
            ("connect", "origin.example", "8.8.8.8"),
        ])

    def test_root_swap_parent_and_final_symlink_never_write_external(self):
        def payload(request):
            if request.url.host == "api.openalex.org":
                return httpx.Response(200, json=self._metadata(), request=request)
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"%PDF-1.7\nbody",
                request=request,
            )

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            base = Path(directory)
            external = base / "external"
            external.mkdir()
            root = base / "root"
            root.mkdir()
            moved = base / "moved"

            def swap(request):
                if request.url.host != "api.openalex.org":
                    root.rename(moved)
                    root.symlink_to(external, target_is_directory=True)
                return payload(request)

            result, _root, _payload = self._run_mock(swap, root=root)
            self.assertEqual(result["error_class"], "public_doi_path_invalid")
            self.assertFalse((external / "public-doi.pdf").exists())
            self.assertFalse((moved / "public-doi.pdf").exists())

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            moved = base / "moved"

            def rename_only(request):
                if request.url.host != "api.openalex.org":
                    root.rename(moved)
                return payload(request)

            result, _root, _payload = self._run_mock(rename_only, root=root)
            self.assertEqual(result["error_class"], "public_doi_path_invalid")
            self.assertFalse((moved / "public-doi.pdf").exists())

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            base = Path(directory)
            real_parent = base / "real-parent"
            real_parent.mkdir()
            actual = real_parent / "root"
            actual.mkdir()
            parent_link = base / "parent-link"
            parent_link.symlink_to(real_parent, target_is_directory=True)
            result, _root, _payload = self._run_mock(
                payload, root=parent_link / "root"
            )
            self.assertEqual(result["error_class"], "public_doi_path_invalid")

            final_link = base / "final-link"
            final_link.symlink_to(actual, target_is_directory=True)
            result, _root, _payload = self._run_mock(payload, root=final_link)
            self.assertEqual(result["error_class"], "public_doi_path_invalid")

    def test_runner_root_capability_rejects_aba_before_connection(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            request = self._request(root)
            moved = base / "moved"
            replacement = base / "replacement"
            root.rename(moved)
            replacement.mkdir()
            root.mkdir()
            connections = []

            def resolver(host, port, **_kwargs):
                return [(
                    socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)
                )]

            def factory(*_args):
                connections.append(True)
                raise AssertionError("root capability must fail before connection")

            result = public_doi.PublicDoiClient(
                resolver=resolver, connection_factory=factory
            ).fetch_source(request)
            self.assertEqual(result["error_class"], "public_doi_path_invalid")
            self.assertEqual(connections, [])
            for path in (moved, root, replacement):
                self.assertFalse((path / "public-doi.pdf").exists())
                self.assertFalse((path / ".public-doi.pdf.tmp").exists())

    def test_in_place_temp_mutation_fails_closed(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)

            def handler(request):
                if request.url.host == "api.openalex.org":
                    return httpx.Response(200, json=self._metadata(), request=request)
                return httpx.Response(
                    200,
                    headers={"content-type": "application/pdf"},
                    content=b"%PDF-1.7\nbody",
                    request=request,
                )

            verify = public_doi._verify_final

            def tamper(root_fd, root_path, size, digest):
                with (root_path / "public-doi.pdf").open("r+b") as output:
                    output.seek(5)
                    output.write(b"X")
                return verify(root_fd, root_path, size, digest)

            with mock.patch.object(public_doi, "_verify_final", side_effect=tamper):
                result, _root, _payload = self._run_mock(handler, root=root)
            self.assertEqual(result["error_class"], "public_doi_path_invalid")
            self.assertFalse((root / "public-doi.pdf").exists())
            self.assertFalse((root / ".public-doi.pdf.tmp").exists())

    def test_fifty_successes_do_not_leak_file_descriptors(self):
        fd_dir = Path("/dev/fd")
        if not fd_dir.is_dir():
            self.skipTest("fd directory is unavailable")

        def handler(request):
            if request.url.host == "api.openalex.org":
                return httpx.Response(200, json=self._metadata(), request=request)
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"%PDF-1.7\nbody",
                request=request,
            )

        transport = httpx.MockTransport(handler)
        before = len(list(fd_dir.iterdir()))
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            base = Path(directory)
            with mock.patch.object(public_doi, "_PinnedTransport", return_value=transport):
                for index in range(50):
                    root = base / str(index)
                    root.mkdir()
                    result = public_doi.PublicDoiClient().fetch_source(
                        self._request(root)
                    )
                    self.assertEqual(result["status"], "success")
        after = len(list(fd_dir.iterdir()))
        self.assertLessEqual(after - before, 1)


if __name__ == "__main__":
    unittest.main()
