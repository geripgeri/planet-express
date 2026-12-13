"""Classify and order Talos and Kubernetes upgrade pull requests."""

import pytest

from scripts.cluster_upgrade.discovery import changed_pins, classify, order
from scripts.cluster_upgrade.model import PinChange, PinKind, PrInfo, RunStop

TALOS_PATH = "infrastructure/units/public/talos/talos-cluster/terragrunt.hcl"
ANSIBLE_PATH = "ansible/roles/proxmox_base/defaults/main.yaml"

TALOS_DIFF = f"""\
diff --git a/{TALOS_PATH} b/{TALOS_PATH}
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -10,3 +10,3 @@
   cluster_name = "example"
-  version = "v1.14.6"
+  version = "v1.14.7"
--- a/{ANSIBLE_PATH}
+++ b/{ANSIBLE_PATH}
@@ -4,3 +4,3 @@
 proxmox_base_enabled: true
-proxmox_base_talos_iso_version: v1.14.6
+proxmox_base_talos_iso_version: v1.14.7
"""

K8S_DIFF = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -11,3 +11,3 @@
   version = "v1.14.7"
-  kubernetes_version = "1.31.4"
+  kubernetes_version = "1.31.5"
"""

ISO_ONLY_DIFF = f"""\
--- a/{ANSIBLE_PATH}
+++ b/{ANSIBLE_PATH}
@@ -4,3 +4,3 @@
  proxmox_base_enabled: true
-proxmox_base_talos_iso_version: v1.14.6
+proxmox_base_talos_iso_version: v1.14.7
"""

PROVIDER_DIFF = """\
--- a/infrastructure/units/public/talos/talos-cluster/providers.tf
+++ b/infrastructure/units/public/talos/talos-cluster/providers.tf
@@ -2,3 +2,3 @@
   source = "siderolabs/talos"
-  version = "0.11.0"
+  version = "0.12.0"
"""

MIXED_DIFF = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -10,4 +10,4 @@
-  version = "v1.14.6"
+  version = "v1.14.7"
-  kubernetes_version = "1.31.4"
+  kubernetes_version = "1.31.5"
"""

UNPAIRED_DIFF = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -1,5 +1,5 @@
-
+  version = "v1.14.7"
-  kubernetes_version = "1.31.4"
+  # no assignment here
-  version = "v1.14.6"
+  other_key = "v1.14.7"
"""

COMMENT_DIFF = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -10,3 +10,3 @@
-  version = "v1.14.6"
+  version = "v1.14.7"
--- a/docs/notes.md
+++ b/docs/notes.md
@@ -1,2 +1,2 @@
-# old note
+# new note
"""

OTHER_KEY_DIFF = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -1,4 +1,4 @@
-  version = "v1.14.6"
+  version = "v1.14.7"
-  cluster_name = "old"
+  cluster_name = "new"
"""

talos_pr = PrInfo(216, "sha216", TALOS_DIFF)
k8s_pr = PrInfo(219, "sha219", K8S_DIFF)
provider_pr = PrInfo(1, "sha1", PROVIDER_DIFF)
another_talos_pr = PrInfo(217, "sha217", TALOS_DIFF)


def test_changed_pins_parses_talos_diff():
    assert changed_pins(TALOS_DIFF) == (
        PinChange(TALOS_PATH, "version", "v1.14.7"),
        PinChange(ANSIBLE_PATH, "proxmox_base_talos_iso_version", "v1.14.7"),
    )


def test_changed_pins_ignores_unpaired_lines():
    assert changed_pins(UNPAIRED_DIFF) == ()


def test_changed_pins_does_not_pair_across_files():
    diff = f"""\
--- a/{TALOS_PATH}
+++ b/{TALOS_PATH}
@@ -1,2 +1,2 @@
-  version = "v1.14.6"
   note = "unchanged"
--- a/{ANSIBLE_PATH}
+++ b/{ANSIBLE_PATH}
@@ -1,2 +1,2 @@
   note = "unchanged"
+  version = "v1.14.7"
"""
    assert changed_pins(diff) == ()


def test_classify_talos_pin():
    assert classify(talos_pr) is PinKind.TALOS


def test_classify_k8s_pin():
    assert classify(k8s_pr) is PinKind.K8S


def test_iso_only_pin_is_out_of_scope():
    assert classify(PrInfo(222, "sha222", ISO_ONLY_DIFF)) is PinKind.OTHER


def test_revert_pr_is_out_of_scope():
    revert = PrInfo(
        226,
        "sha226",
        TALOS_DIFF,
        "Revert cluster upgrade",
        "revert-cluster-upgrade",
    )
    assert classify(revert) is PinKind.OTHER


def test_provider_bump_is_out_of_scope():
    assert classify(provider_pr) is PinKind.OTHER


def test_mixed_pins_are_out_of_scope():
    assert classify(PrInfo(2, "sha2", MIXED_DIFF)) is PinKind.OTHER


def test_empty_diff_is_out_of_scope():
    assert classify(PrInfo(3, "sha3", "")) is PinKind.OTHER


def test_comment_change_in_other_file_is_out_of_scope():
    # A pin change plus a non-assignment edit elsewhere must not be merged.
    assert changed_pins(COMMENT_DIFF) == (PinChange(TALOS_PATH, "version", "v1.14.7"),)
    pr = PrInfo(4, "sha4", COMMENT_DIFF)
    assert classify(pr) is PinKind.OTHER


def test_unexpected_key_in_expected_file_is_out_of_scope():
    pr = PrInfo(5, "sha5", OTHER_KEY_DIFF)
    assert classify(pr) is PinKind.OTHER


def test_order_sorts_and_reports():
    in_scope, out = order([k8s_pr, provider_pr, talos_pr])
    assert [p.number for p in in_scope] == [216, 219]
    assert [p.number for p in out] == [1]


def test_order_stops_on_duplicate_kind():
    with pytest.raises(RunStop, match="two talos"):
        order([talos_pr, another_talos_pr])
