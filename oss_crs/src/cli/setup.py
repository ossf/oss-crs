diff --git a/oss_crs/src/cli/setup.py b/oss_crs/src/cli/setup.py
index 0000000..0000000 100644
--- a/oss_crs/src/cli/setup.py
+++ b/oss_crs/src/cli/setup.py
@@ -68,15 +68,28 @@ def check_docker_driver() -> CheckResult:
     \"\"\"Check if Docker is using cgroupfs driver.\"\"\"
     is_cgroupfs, driver = check_docker_cgroup_driver()
+
     if driver == "docker_not_found":
         return CheckResult(ok=False, detail="Docker not found in PATH")
-    elif driver == "timeout":
+    if driver == "timeout":
         return CheckResult(ok=False, detail="Docker daemon not responding")
-    elif is_cgroupfs:
+
+    # An unreachable daemon is an environment/runtime failure, not a
+    # misconfigured cgroup driver. Do not offer to rewrite daemon.json:
+    # Docker must be reachable before its driver can be inspected.
+    if driver == "unreachable" or driver.startswith("unreachable:"):
+        reason = driver.partition(":")[2].strip()
+        detail = "Docker daemon not reachable"
+        if reason:
+            detail = f"{detail}: {reason}"
+        return CheckResult(ok=False, detail=detail)
+
+    if is_cgroupfs:
         return CheckResult(ok=True, detail="cgroupfs")
-    else:
-        return CheckResult(
-            ok=False, detail=f"using '{driver}', needs 'cgroupfs'", needs_fix=True
-        )
+
+    return CheckResult(
+        ok=False, detail=f"using '{driver}', needs 'cgroupfs'", needs_fix=True
+    )
