"""Local test utility simulating a Hikvision DS-2CD7A46G0/P-LZHS ANPR HTTP POST."""

from __future__ import annotations

import argparse
import base64
import struct
from datetime import datetime
from urllib.parse import urlsplit

import requests

from config import Config

# Valid 32x32 baseline JFIF JPEG (645 bytes).
_SAMPLE_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAMCAgMCAgMDAwMEAwMEBQgFBQQEBQoHBwYIDAoMDAsK"
    "CwsNDhIQDQ4RDgsLEBYQERMUFRUVDA8XGBYUGBIUFRT/2wBDAQMEBAUEBQkFBQkUDQsNFBQUFBQU"
    "FBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBT/wAARCAAgACADASIAA"
    "hEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAA"
    "F9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3OD"
    "k6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6"
    "ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAw"
    "EBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBh"
    "JBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1"
    "RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uL"
    "m6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD5sooor9"
    "jICiiigAooooAKKKKAP//Z"
)


def make_dummy_jpeg(extra_comment_bytes: int = 0) -> bytes:
    """Return a valid JPEG payload, optionally padded with a valid JPEG COM segment."""
    jpeg = base64.b64decode(_SAMPLE_JPEG_B64)
    if extra_comment_bytes <= 0:
        return jpeg
    # Insert a standard JPEG COM (0xFF 0xFE) marker right after the 20-byte SOI + APP0 JFIF header.
    comment = b"HIKVISION-ANPR-TEST-SCENE-" + (b"X" * extra_comment_bytes)
    com_segment = b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment
    return jpeg[:20] + com_segment + jpeg[20:]


def build_sample_anpr_xml(
    *,
    plate: str,
    direction: str,
    vehicle_type: str,
    country: str,
    camera_ip: str,
    channel_id: str,
    timestamp: str,
) -> str:
    """Build a realistic Hikvision EventNotificationAlert ANPR XML payload."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
    <ipAddress>{camera_ip}</ipAddress>
    <portNo>80</portNo>
    <protocol>HTTP</protocol>
    <macAddress>00:11:22:33:44:55</macAddress>
    <channelID>{channel_id}</channelID>
    <dateTime>{timestamp}</dateTime>
    <activePostCount>1</activePostCount>
    <eventType>ANPR</eventType>
    <eventState>active</eventState>
    <eventDescription>ANPR</eventDescription>
    <ANPR>
        <licensePlate>{plate}</licensePlate>
        <line>1</line>
        <direction>{direction}</direction>
        <confidenceLevel>98</confidenceLevel>
        <plateType>normal</plateType>
        <plateColor>white</plateColor>
        <licenseBright>0</licenseBright>
        <country>{country}</country>
        <vehicleType>{vehicle_type}</vehicleType>
        <vehicleInfo>
            <vehicleType>{vehicle_type}</vehicleType>
            <color>white</color>
        </vehicleInfo>
        <pictureInfoList>
            <pictureInfo>
                <fileName>licensePlatePicture.jpg</fileName>
                <type>licensePlatePicture</type>
                <dataType>0</dataType>
            </pictureInfo>
            <pictureInfo>
                <fileName>detectionPicture.jpg</fileName>
                <type>detectionPicture</type>
                <dataType>0</dataType>
            </pictureInfo>
        </pictureInfoList>
    </ANPR>
    <UUID>test-anpr-event-0001</UUID>
    <picNum>2</picNum>
</EventNotificationAlert>
"""


def main() -> None:
    cfg = Config.from_env()
    default_url = f"http://127.0.0.1:{cfg.listen_port}{cfg.endpoint_path}"

    parser = argparse.ArgumentParser(description="Simulate a Hikvision ANPR HTTP Listening POST.")
    parser.add_argument("--url", default=default_url, help=f"Target webhook URL (default: {default_url})")
    parser.add_argument("--plate", default="DXB-A-48291", help="License plate string to send")
    parser.add_argument("--direction", default="enter", help="Vehicle direction (e.g. enter, leave, forward)")
    parser.add_argument("--vehicle-type", default="car", help="Vehicle type (e.g. car, suv, truck)")
    parser.add_argument("--country", default="ARE", help="Country/region code in XML")
    parser.add_argument("--camera-ip", default="10.168.201.70", help="Camera IP metadata inside anpr.xml")
    parser.add_argument("--channel-id", default="1", help="Camera channelID")
    parser.add_argument("--raw-xml", action="store_true", help="Send raw XML body instead of multipart/form-data")
    args = parser.parse_args()

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    xml_payload = build_sample_anpr_xml(
        plate=args.plate,
        direction=args.direction,
        vehicle_type=args.vehicle_type,
        country=args.country,
        camera_ip=args.camera_ip,
        channel_id=args.channel_id,
        timestamp=now_iso,
    )

    if args.raw_xml:
        response = requests.post(
            args.url,
            data=xml_payload.encode("utf-8"),
            headers={"Content-Type": "application/xml; charset=utf-8"},
            timeout=10,
        )
    else:
        plate_crop_jpg = make_dummy_jpeg(extra_comment_bytes=0)
        full_scene_jpg = make_dummy_jpeg(extra_comment_bytes=2048)
        files = [
            ("anpr.xml", ("anpr.xml", xml_payload.encode("utf-8"), "text/xml; charset=utf-8")),
            ("licensePlatePicture.jpg", ("licensePlatePicture.jpg", plate_crop_jpg, "image/jpeg")),
            ("detectionPicture.jpg", ("detectionPicture.jpg", full_scene_jpg, "image/jpeg")),
        ]
        response = requests.post(args.url, files=files, timeout=10)

    print(f"POST {args.url} -> HTTP {response.status_code}: {response.text}")

    parts = urlsplit(args.url)
    health_url = f"{parts.scheme}://{parts.netloc}/health"
    try:
        health_resp = requests.get(health_url, timeout=5)
        print(f"GET {health_url} -> HTTP {health_resp.status_code}: {health_resp.text}")
    except requests.RequestException as exc:
        print(f"GET {health_url} failed: {exc}")


if __name__ == "__main__":
    main()
