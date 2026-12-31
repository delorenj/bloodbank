"""The closed command and operation boundary."""
import copy
import tempfile
import unittest

import contract
import testkit
import wire


class Boundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = testkit.schema_tree(cls.temp.name)
        cls.contract = testkit.Effects().contract(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def operation(self, name="wireless_pair", schema=testkit.FIXTURE["$id"]):
        return contract.Operation(name, schema, lambda *a: True, lambda *a: None)

    def test_scope_is_closed(self):
        self.assertTrue(self.contract.valid_scope(testkit.SCOPE))
        changes = [
            lambda s: s.update(operation="other"), lambda s: s.update(operation=["wireless_pair"]),
            lambda s: s.update(extra=1), lambda s: s["resource"].update(extra="x"),
            lambda s: s["resource"].update(id="has space"), lambda s: s["resource"].update(id="newline\n"),
            lambda s: s["resource"].update(kind="newline\n"),
            lambda s: s["parameters"].update(extra="x"), lambda s: s["parameters"].pop("port"),
            lambda s: s["parameters"].update(port="37000"), lambda s: s["parameters"].update(port=True),
            lambda s: s["parameters"].update(port=65536), lambda s: s["parameters"].update(password="x"),
        ]
        for index, change in enumerate(changes):
            with self.subTest(index):
                scope = copy.deepcopy(testkit.SCOPE)
                change(scope)
                self.assertFalse(self.contract.valid_scope(scope))
        for value in (None, [], "wireless_pair", {}):
            self.assertFalse(self.contract.valid_scope(value))

    def test_command_is_closed_and_addressed(self):
        good = testkit.command("00000000-0000-4000-8000-000000000001", wire.b64encode(bytes(32)))
        self.assertTrue(self.contract.valid_command(good, testkit.SUBJECT))
        self.assertFalse(self.contract.valid_command(good, "bloodbank.cmd.project.device.enroll"))
        changes = [
            lambda e: e.update(unregistered="x"), lambda e: e["actor"].update(extra="x"),
            lambda e: e["data"].update(extra="x"), lambda e: e["data"]["secret_ref"].update(extra="x"),
            lambda e: e["data"]["scope"]["parameters"].update(extra="x"), lambda e: e.update(type="bloodbank.fixture.fixture.other"),
            lambda e: e.update(kind="event"), lambda e: e.update(delivery="fanout"), lambda e: e.pop("idempotency_key"),
            lambda e: e["ephemeralproof"].update(extra="x"), lambda e: e.pop("ephemeralproof"),
        ]
        for index, change in enumerate(changes):
            with self.subTest(index):
                bad = copy.deepcopy(good)
                change(bad)
                self.assertFalse(self.contract.valid_command(bad, testkit.SUBJECT))

    def test_only_registered_profile_commands_can_be_operations(self):
        enroll = "https://33god.dev/schemas/bloodbank/project/device.enroll.json"
        trees = contract.guard.Schemas(self.root)
        ordinary = next(d["$id"] for _, d in trees.entries if d["$id"].endswith("device.enroll.json") or d["$id"] == enroll)
        for operations in ([], [self.operation(schema="https://fixture.invalid/none.json")], [self.operation(schema=ordinary)],
                           [self.operation(schema=contract.PROFILE)], [self.operation(name="other")], [self.operation()] * 2):
            with self.assertRaises(contract.ContractError):
                contract.Contract(operations, schemas=self.root)

    def test_open_parameters_or_mismatched_address_refused(self):
        def opened(document):
            del document["properties"]["data"]["properties"]["scope"]["properties"]["parameters"]["additionalProperties"]

        def readdressed(document):
            document["properties"]["subject"]["const"] = "bloodbank.cmd.fixture.fixture.other"

        def unnamed(document):
            del document["properties"]["data"]["properties"]["scope"]["properties"]["operation"]
        for change in (opened, readdressed, unnamed):
            document = copy.deepcopy(testkit.FIXTURE)
            change(document)
            with tempfile.TemporaryDirectory() as directory, self.assertRaises(contract.ContractError):
                contract.Contract([self.operation()], schemas=testkit.schema_tree(directory, document))

    def test_authorize_needs_a_real_true(self):
        effects = testkit.Effects()
        effects.authorize = lambda caller, scope: "yes"
        self.assertFalse(effects.contract(self.root).authorize("caller", testkit.SCOPE))


if __name__ == "__main__":
    unittest.main()
