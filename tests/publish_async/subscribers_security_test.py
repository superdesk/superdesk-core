import json

from bson import ObjectId

from superdesk.tests import TestCase, setup_db_user
from superdesk.types import SubscriberDestination, SubscribersResource, SubscriberType
from superdesk.publish_async.resources.subscribers.service import SubscribersService


class SubscribersSecurityTestCase(TestCase):
    def setUp(self):
        self.endpoint = "subscribers"
        self.service = SubscribersService()
        self.headers = [("Content-Type", "application/json")]

    async def test_nosql_injection_password_regex(self):
        """
        Test that we cannot use regex to guess the password in destinations.config
        """
        await setup_db_user(self, None)

        # Create a subscriber with a password
        subscriber = {
            "name": "Vulnerable Subscriber",
            "is_active": True,
            "email": "test@example.com",
            "subscriber_type": "digital",
            "destinations": [
                {
                    "name": "Test Destination",
                    "format": "json",
                    "delivery_type": "http_push",
                    "config": {"password": "SuperSecretPassword123", "url": "http://example.com"},
                }
            ],
        }

        await self.service.create([subscriber])

        # Attempt to find the subscriber by guessing the password start
        # This should be BLOCKED

        # Regex matching "Super.*"
        where_clause = {"destinations.config.password": {"$regex": "^Super"}}

        response = await self.client.get(
            f"/api/{self.endpoint}", query_string={"where": json.dumps(where_clause)}, headers=self.headers
        )

        self.assertEqual(response.status_code, 400, "Should return 400 Bad Request when filtering by sensitive field")

    def test_keeps_destination_secrets_when_update_omits_config(self):
        original = SubscribersResource(
            id=ObjectId(),
            name="Subscriber",
            subscriber_type=SubscriberType.DIGITAL,
            email="test@example.com",
            destinations=[
                SubscriberDestination(
                    _id="destination-1",
                    name="Destination",
                    format="json",
                    delivery_type="http_push",
                    config={"password": "secret"},
                )
            ],
        )
        updates = {
            "destinations": [
                {
                    "_id": "destination-1",
                    "name": "Destination",
                    "format": "json",
                    "delivery_type": "http_push",
                }
            ]
        }

        self.service.keep_destinations_secrets(updates, original)

        self.assertEqual(updates["destinations"][0]["config"], {"password": "secret"})

    async def test_get_subscriber_with_destination_missing_config(self):
        await setup_db_user(self, None)
        subscriber = {
            "name": "No Config Subscriber",
            "is_active": True,
            "email": "no-config@example.com",
            "subscriber_type": "digital",
            "destinations": [
                {
                    "name": "No Config Destination",
                    "format": "json",
                    "delivery_type": "http_push",
                }
            ],
        }
        await self.service.create([subscriber])

        response = await self.test_client.get(f"/api/{self.endpoint}", headers=self.headers)

        self.assertEqual(response.status_code, 200, await response.get_data())
        items = (await response.get_json())["_items"]
        item = next(item for item in items if item["name"] == "No Config Subscriber")
        self.assertIsNone(item["destinations"][0].get("config"))
