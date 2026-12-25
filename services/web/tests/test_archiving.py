"""Exercise reversible deployments with one game port and private temporary storage."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
from fastapi.testclient import TestClient


class ArchiveTests(unittest.TestCase):
    def test_archive_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            sites, games = base / "sites", base / "games"
            for path in (sites / "demo", games / "demo"):
                path.mkdir(parents=True)
            (sites / "demo/index.html").write_text("hello")
            state = games / "demo/state.json"
            state.write_text('{"score":99}')
            containers = {"wendy-game-demo"}

            async def docker(args, check=True):
                output = ""
                if args[0] == "ps":
                    output = "id" if containers else ""
                elif args[0] == "rm":
                    containers.remove(args[1])
                elif args[0] == "run":
                    containers.add(args[args.index("--name") + 1])
                    if f"0.0.0.0:{main.BASE_PORT}:8000" in args:
                        return subprocess.CompletedProcess(args, 125, "", "port is already allocated")
                    self.assertIn("0.0.0.0::8000", args)
                elif args[0] == "port":
                    output = "0.0.0.0:49153"
                return subprocess.CompletedProcess(args, 0, output, "")

            with patch.multiple(main, SITES_DIR=sites, GAMES_DIR=games, PORTS_FILE=games / "ports.json",
                                DEPLOY_TOKEN="site-test", GAMES_TOKEN="game-test", MAX_GAMES=1, _docker=docker):
                main._save_ports({"demo": main.BASE_PORT})
                client = TestClient(main.app)
                for kind in ("site", "game"):
                    endpoint = f"/api/deployments/{kind}"
                    url = f"{endpoint}/demo"
                    headers = {"Authorization": f"Bearer {kind}-test"}
                    self.assertEqual(client.post(url + "/archive").status_code, 401)
                    for _ in range(2):
                        self.assertEqual(client.post(url + "/archive", headers=headers).status_code, 200)
                    inventory = client.get(endpoint, headers=headers).json()
                    self.assertEqual(inventory["active"], [])
                    self.assertEqual(inventory["archived"], ["demo"])
                    if kind == "site":
                        self.assertEqual(client.get("/demo/").status_code, 404)
                        self.assertEqual(client.get("/.archived/demo/index.html").status_code, 404)
                    else:
                        self.assertFalse(containers)
                        self.assertEqual(inventory["free_slots"], 1)
                        main._save_ports({"other": main.BASE_PORT, "legacy": main.BASE_PORT + 10})
                        full = client.get(endpoint, headers=headers).json()
                        self.assertEqual(full["free_slots"], 0)
                        self.assertEqual(full["using_slots"], ["other"])
                        self.assertEqual(client.post(url + "/restore", headers=headers).status_code, 503)
                        main._save_ports({})
                    for _ in range(2):
                        self.assertEqual(client.post(url + "/restore", headers=headers).status_code, 200)
                    self.assertEqual(client.get(endpoint, headers=headers).json()["active"], ["demo"])
                self.assertEqual(client.get("/demo/").text, "hello")
                self.assertEqual(main._load_ports("port")["demo"], 49153)
                self.assertEqual(main._load_ports()["demo"], main.BASE_PORT)
                self.assertEqual(state.read_text(), '{"score":99}')
                self.assertEqual(containers, {"wendy-game-demo"})
