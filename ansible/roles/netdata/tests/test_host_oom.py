"""host_oom: OOM вне bughunt.slice. Дерево cgroup — во временном каталоге."""
import importlib.util
import os
import tempfile
import unittest

FILES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "files")
spec = importlib.util.spec_from_file_location("host_oom", os.path.join(FILES, "host_oom.py"))
ho = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ho)


class Kills(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def put(self, name, n):
        os.makedirs(os.path.join(self.root, name), exist_ok=True)
        with open(os.path.join(self.root, name, "memory.events"), "w") as f:
            f.write(f"low 0\nhigh 0\nmax 9\noom 3\noom_kill {n}\noom_group_kill 0\n")

    def test_hunt_kills_are_ignored_and_the_rest_counted(self):
        self.put("system.slice", 60)
        self.put("kubepods.slice", 4)
        self.put("bughunt.slice", 0)
        before = ho.kills(self.root)
        self.put("bughunt.slice", 7)
        self.assertEqual(ho.delta(before, ho.kills(self.root)), 0)
        self.put("kubepods.slice", 5)
        self.assertEqual(ho.delta(before, ho.kills(self.root)), 1)

    def test_new_and_recreated_cgroups(self):
        self.assertEqual(ho.delta({"system.slice": 60}, {"system.slice": 60, "new.slice": 2}), 2)
        self.assertEqual(ho.delta({"a.slice": 5, "b.slice": 1}, {"a.slice": 0, "b.slice": 2}), 1)

    def test_unreadable_tree_is_an_error_not_zero(self):
        with self.assertRaises(RuntimeError):
            ho.kills(self.root)


if __name__ == "__main__":
    unittest.main()
