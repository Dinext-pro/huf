"""Yandex SpeechKit v3 recognition for Huf audio recordings."""

import base64
import json
import re
from time import monotonic, sleep

import requests

MODEL = "yandex-speechkit/general"
BASE_URL = "https://stt.api.cloud.yandex.net"
OPERATION_URL = "https://operation.api.cloud.yandex.net/operations"
TIMEOUT = 20
POLL_INTERVAL = 0.5


class SpeechKitError(Exception):
    """The recognition service failed without returning usable results."""


def recognize(audio, api_key, folder_id, language=None, *, timeout=TIMEOUT):
    language = (language or "ru-RU").replace("_", "-")
    if language == "ru":
        language = "ru-RU"
    elif language == "en":
        language = "en-US"

    headers = {"Authorization": f"Api-Key {api_key}", "x-folder-id": folder_id}
    payload = {
        "content": base64.b64encode(audio).decode("ascii"),
        "recognitionModel": {
            "model": "general",
            "audioFormat": {"containerAudio": {"containerAudioType": "WAV"}},
            "textNormalization": {"textNormalization": "TEXT_NORMALIZATION_ENABLED"},
            "languageRestriction": {
                "restrictionType": "WHITELIST",
                "languageCode": [language],
            },
        },
    }
    deadline = monotonic() + timeout
    poll_interval = 2 if timeout > TIMEOUT else POLL_INTERVAL
    upload_read_timeout = 30 if timeout > TIMEOUT else 3

    def remaining_time():
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def request(method, url, *, read_timeout=3, **options):
        remaining = remaining_time()
        response = session.request(
            method,
            url,
            headers=headers,
            timeout=(min(remaining, 3), min(remaining, read_timeout)),
            allow_redirects=False,
            **options,
        )
        if response.status_code != 200:
            response.close()
            raise SpeechKitError
        return response

    def get_operation(method, url, **options):
        response = request(method, url, **options)
        try:
            return response.json()
        finally:
            response.close()

    try:
        with requests.Session() as session:
            operation = get_operation(
                "POST", f"{BASE_URL}/stt/v3/recognizeFileAsync", json=payload, read_timeout=upload_read_timeout
            )
            operation_id = operation["id"]
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", operation_id):
                raise SpeechKitError
            while not operation.get("done") and not operation.get("error"):
                sleep(min(poll_interval, remaining_time()))
                operation = get_operation("GET", f"{OPERATION_URL}/{operation_id}")
            if operation.get("error"):
                raise SpeechKitError
            response = request(
                "GET",
                f"{BASE_URL}/stt/v3/getRecognition",
                params={"operation_id": operation_id},
                stream=True,
            )
            try:
                segments = {}
                for line in response.iter_lines():
                    remaining_time()
                    if not line:
                        continue
                    event = json.loads(line)
                    if event.get("error"):
                        raise SpeechKitError
                    result = event["result"]
                    if "final" in result:
                        index = int(result["audioCursors"]["finalIndex"])
                        alternatives = result["final"]["alternatives"]
                    elif "finalRefinement" in result:
                        refinement = result["finalRefinement"]
                        index = int(refinement["finalIndex"])
                        alternatives = refinement["normalizedText"]["alternatives"]
                    else:
                        continue
                    if alternatives:
                        segments[index] = alternatives[0]["text"].strip()
                return " ".join(segments[index] for index in sorted(segments) if segments[index])
            finally:
                response.close()
    except requests.Timeout:
        raise TimeoutError from None
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError):
        raise SpeechKitError from None
