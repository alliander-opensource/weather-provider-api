# SPDX-FileCopyrightText: 2021-2026 Alliander N.V.
#
# SPDX-License-Identifier: MPL-2.0

"""KNMI MQTT notifications with off-callback downloads and acknowledgement after storage."""

import os
import ssl
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import Event
from typing import Literal, Self

import paho.mqtt.client as mqtt
from loguru import logger
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from pydantic import AwareDatetime, BaseModel, Field
from weather_provider_api.weather.sources.knmi.client.downloads import KDPDownloads
from weather_provider_api.weather.sources.knmi.client.kdp import KDPDataset, validate_filename


class _NotificationData(BaseModel):
    dataset_name: str = Field(alias="datasetName")
    dataset_version: str = Field(alias="datasetVersion")
    filename: str


class KDPNotification(BaseModel):
    """The CloudEvent fields required to route a KDP file creation or update."""

    type: Literal["nl.knmi.dataplatform.file.created.v1", "nl.knmi.dataplatform.file.updated.v1"]
    id: str = Field(min_length=1)
    time: AwareDatetime
    data: _NotificationData

    @property
    def dataset(self) -> KDPDataset:
        """Identify the notified dataset."""
        return KDPDataset(self.data.dataset_name, self.data.dataset_version)

    @classmethod
    def from_message(cls, topic: str, payload: bytes) -> Self:
        """Validate the payload against its exact MQTT topic before downloading."""
        notification = cls.model_validate_json(payload)
        dataset = notification.dataset
        validate_filename(notification.data.filename)
        action = notification.type.split(".")[-2]
        expected = f"dataplatform/file/v1/{dataset.name}/{dataset.version}/{action}"
        if topic != expected:
            raise ValueError(f"KDP notification topic does not match its payload: {topic!r}")
        return notification


@dataclass(frozen=True)
class _Message:
    topic: str
    payload: bytes
    mid: int
    qos: int


class KDPNotificationSubscriber:
    """Subscribe multiple datasets on one persistent MQTT session.

    Run in a dedicated ingestion process/thread, not once per HTTP request or API
    worker. Downloads occur in run(), never in Paho's network callbacks. Unhandled
    download failures stop the subscriber without acknowledging the failed event;
    restarting with the same client ID permits broker replay for up to 24 hours.
    """

    def __init__(
            self,
            downloads: KDPDownloads,
            datasets: Iterable[KDPDataset],
            *,
            client_id: str,
            token: str | None = None,
            queue_size: int = 1000,
            on_notification: Callable[[KDPNotification], None] | None = None,
    ) -> None:
        """Require a stable, deployment-unique client ID and a notification-service key."""
        if not client_id:
            raise ValueError("KDP MQTT requires a stable client_id")
        notification_token = token if token is not None else os.environ.get("KNMI_NOTIFICATION_SERVICE_KEY")
        if not notification_token:
            raise ValueError("KDP MQTT requires a token or KNMI_NOTIFICATION_SERVICE_KEY")
        if queue_size <= 0:
            raise ValueError("KDP MQTT queue_size must be positive")
        self.downloads = downloads
        self.on_notification = on_notification
        self.datasets = frozenset(datasets)
        if not self.datasets:
            raise ValueError("KDP MQTT requires at least one dataset")
        self._messages: Queue[_Message] = Queue(maxsize=queue_size)
        self._stop = Event()
        self._failure: RuntimeError | None = None
        self._started = False
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv5,
            transport="websockets",
            manual_ack=True,
        )
        self.client.tls_set(tls_version=ssl.PROTOCOL_TLS_CLIENT)
        self.client.username_pw_set("token", notification_token)
        self.client.on_connect = self._on_connect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_message = self._on_message

    def _fail(self, message: str) -> None:
        logger.error(message)
        self._failure = RuntimeError(message)
        self._stop.set()
        self.client.disconnect()

    def _on_connect(
            self,
            client: mqtt.Client,
            userdata: object,
            flags: mqtt.ConnectFlags,
            reason_code: ReasonCode,
            properties: Properties | None,
    ) -> None:
        if reason_code.is_failure:
            self._fail(f"KDP MQTT connection rejected: {reason_code}")
            return
        topics = [
            (dataset.notification_topic, 1)
            for dataset in sorted(self.datasets, key=lambda dataset: (dataset.name, dataset.version))
        ]
        result, _ = client.subscribe(topics)
        if result != mqtt.MQTT_ERR_SUCCESS:
            self._fail(f"KDP MQTT subscription failed: {result}")

    def _on_subscribe(
            self,
            client: mqtt.Client,
            userdata: object,
            mid: int,
            reason_codes: list[ReasonCode],
            properties: Properties | None,
    ) -> None:
        if any(code.is_failure for code in reason_codes):
            self._fail(f"KDP MQTT subscription rejected: {reason_codes}")
        elif any(code.value != 1 for code in reason_codes):
            self._fail("KDP MQTT subscription did not grant QoS 1; replay cannot be guaranteed")

    def _on_message(self, client: mqtt.Client, userdata: object, message: mqtt.MQTTMessage) -> None:
        try:
            self._messages.put_nowait(_Message(message.topic, bytes(message.payload), message.mid, message.qos))
        except Full:
            self._fail("KDP MQTT queue is full; disconnecting without acknowledgement for later replay")

    def stop(self) -> None:
        """Request shutdown after the current download, leaving queued messages unacknowledged."""
        self._stop.set()

    def _process_message(self, message: _Message) -> None:
        try:
            notification = KDPNotification.from_message(message.topic, message.payload)
            if notification.dataset not in self.datasets:
                raise ValueError("KDP notification belongs to an unsubscribed dataset")
        except ValueError as error:
            # Poison messages cannot be recovered by replay; log and acknowledge them.
            logger.error("Rejected KDP notification: {}", error)
        else:
            if self.on_notification is None:
                self.downloads.download_notified_file(notification.dataset, notification.data.filename)
            else:
                self.on_notification(notification)
        result = self.client.ack(message.mid, message.qos)
        if result != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"KDP MQTT acknowledgement failed: {result}")

    def run(self) -> None:
        """Block until stopped or failed, reconnecting with a 24-hour persistent session."""
        if self._started:
            raise RuntimeError("Create a new subscriber instance to restart the KDP MQTT session")
        self._started = True
        properties = Properties(PacketTypes.CONNECT)
        properties.SessionExpiryInterval = 24 * 60 * 60
        try:
            result = self.client.connect(
                host="mqtt.dataplatform.knmi.nl",
                port=443,
                keepalive=60,
                clean_start=False,
                properties=properties,
            )
            if result != mqtt.MQTT_ERR_SUCCESS:
                raise RuntimeError(f"KDP MQTT connection failed: {result}")
            result = self.client.loop_start()
            if result != mqtt.MQTT_ERR_SUCCESS:
                raise RuntimeError(f"KDP MQTT network loop failed: {result}")
            while not self._stop.is_set():
                try:
                    message = self._messages.get(timeout=0.5)
                except Empty:
                    continue
                self._process_message(message)
            if self._failure is not None:
                raise self._failure
        finally:
            self.client.disconnect()
            self.client.loop_stop()
