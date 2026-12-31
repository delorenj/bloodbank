"""Run an adapter program behind the real ingress, on a private broker, before anything is deployed.

    try_program.py PROGRAM [ARG...] < {"scope", "settings", "steps": [{"secret", "parameters"}, ...]}

Each step sends its secret with the real `bb-emit --secret-stdin`, for the scope with those parameters changed.
Then a new owner gets every stored command once more. It prints one JSON line: `exits` (one per step), `commands`
(their data), `answers` (the replies' data) and `leaked` (each secret found in a stream, a file, the journal or an
output, so it must be empty). Exit 77: this machine has no nats-py, nats-server or openssl.

It uses the fixture of test_service.py, so for now it serves the one registered command, bloodbank.project.device.pair.
"""
import asyncio
import json
import sys
import unittest

try:
    import program
    import service
    import test_service
    import wire
except ImportError as error:
    print(f"no {error.name}", file=sys.stderr)
    raise SystemExit(77)

SECONDS = 60


class Trial(test_service.Live):
    def operations(self, spawn):
        return program.operations(sys.argv[1:], spawn, plan["settings"], {"wireless_pair": test_service.PAIR}, SECONDS)

    async def delivered(self, count):
        for _ in range(SECONDS * 20):
            info = await self.js.consumer_info(service.STREAM, test_service.CONSUMER)
            if (info.num_pending, info.num_ack_pending) == (0, 0) and info.delivered.consumer_seq >= count:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("commands are still waiting")

    async def runTest(self):
        self.effects = self
        exits, outputs, secrets = [], [], [step["secret"].encode() for step in plan["steps"]]
        async with self.running():
            for step, secret in zip(plan["steps"], secrets):
                test_service.SCOPE = {**plan["scope"], "parameters": {**plan["scope"]["parameters"], **step.get("parameters", {})}}
                sent = await asyncio.to_thread(self.send, secret=secret)
                exits.append(sent.returncode)
                outputs.append(sent.stdout + sent.stderr)
                await self.delivered(exits.count(0))
        first = await self.stored()
        async with self.running():
            for subject, command in first:
                if subject == test_service.SUBJECT:
                    await self.js.publish(subject, wire.canonical(command))
            await self.delivered(2 * exits.count(0))
        stored = await self.stored()
        kept = b"".join([*outputs, *(file.read_bytes() for file in self.dir.rglob("*") if file.is_file())])
        result.update(
            exits=exits, commands=[each["data"] for subject, each in first if subject == test_service.SUBJECT],
            answers=[each["data"] for subject, each in stored if subject == test_service.REPLY],
            leaked=[secret.decode() for secret in secrets if secret in kept or wire.b64encode(secret).encode() in kept])


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: try_program.py PROGRAM [ARG...]", file=sys.stderr)
        raise SystemExit(2)
    plan, result = json.load(sys.stdin), {}
    done = unittest.TextTestRunner(stream=sys.stderr).run(unittest.TestSuite([Trial()]))
    if done.skipped:
        raise SystemExit(77)
    print(json.dumps(result))
    raise SystemExit(0 if done.wasSuccessful() else 1)
