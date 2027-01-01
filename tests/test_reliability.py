"""Regression tests requiring no GPU, Windows installation, or live AI server."""
import contextlib
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import benchmark_reliability as reliability
import undervolt_sweep as uv
import bench_suite as suite


class HelpersTest(unittest.TestCase):
    def test_count_validation(self):
        self.assertTrue(reliability.count_prefix_ok("1\n2\n3", "length"))
        self.assertTrue(reliability.count_prefix_ok("1\n2\n3", "stop", target=3))
        self.assertTrue(reliability.count_prefix_ok("\n".join(map(str, range(1, 10))) + "\n1", "length"))
        for text, reason in [("1\n3", "length"), ("1\n2\n2", "length"),
                             ("1\n2", "stop"), ("1\n2\nthree", "length"),
                             ("", "length"), ("1", "length")]:
            with self.subTest(text=text):
                self.assertFalse(reliability.count_prefix_ok(text, reason))

    def test_energy_includes_idle_and_excludes_post_request(self):
        rows = [{"monotonic_s": t, "power_w": p}
                for t, p in [(0, 10), (1, 100), (2, 10), (3, 999)]]
        self.assertAlmostEqual(reliability.estimate_energy(rows, 0, 2, "power_w"), 110.0)
        self.assertAlmostEqual(reliability.estimate_energy(rows, .5, 1.5, "power_w"), 77.5)
        self.assertIsNone(reliability.estimate_energy(rows, 0, 2, "other"))
        self.assertIsNone(reliability.estimate_energy([rows[0], rows[3]], 0, 3, "power_w"))
        self.assertIsNone(reliability.estimate_energy(rows[:1], 0, 1, "power_w"))

    def test_metrics_reject_stale_ambiguous_and_wrong_token_counts(self):
        good = {"time": 101, "output_tokens": 10, "decode_tok_s": 12}
        stale = {"time": 50, "output_tokens": 10}
        mismatch = {"time": 101, "output_tokens": 20}
        self.assertEqual(uv.request_record({"requests": [stale, good, mismatch]}, 100, 2, 10), (good, ""))
        for records in ([stale], [mismatch], [good, dict(good)]):
            rec, note = uv.request_record({"requests": records}, 100, 2, 10)
            self.assertFalse(rec)
            self.assertTrue(note)
        exact = dict(good, request_id="r")
        self.assertEqual(uv.request_record({"requests": [good, exact]}, 100, 2, 10, "r"), (exact, ""))

    def test_gpu_query_refuses_multiple_nvidia_devices(self):
        with patch.object(uv, "run_cmd", return_value=(0, "187\n200")):
            with self.assertRaisesRegex(uv.StopSweep, "Multiple NVIDIA"):
                uv.smi_query(["power.limit"])

    def test_hwinfo_does_not_mix_integrated_gpu_sensors(self):
        h = Mock()
        h.read_sensors.return_value = {"ok": True, "readings": [
            {"sensor": "GPU Intel", "label": "GPU Core Load", "value": 2},
            {"sensor": "GPU Intel", "label": "GPU Temperature", "value": 40},
            {"sensor": "GPU NVIDIA", "label": "GPU Core Load", "value": 98},
            {"sensor": "GPU NVIDIA", "label": "GPU Temperature", "value": 70},
        ]}
        probe = uv.Sampler(h)
        probe.resolve()
        sample = probe.sample_once()
        self.assertEqual(sample["temp_c"], 70)
        self.assertEqual(sample["core_load_pct"], 98)

    def test_ambiguous_gpu_sensor_group_is_rejected(self):
        h = Mock()
        h.read_sensors.return_value = {"ok": True, "readings": [
            {"sensor": name, "label": "GPU Core Load", "value": 1}
            for name in ("NVIDIA A", "NVIDIA B")]}
        with self.assertRaises(uv.StopSweep):
            uv.Sampler(h).resolve()


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.context = contextlib.redirect_stdout(io.StringIO())
        self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.options = ["--outdir", self.tmp.name, "--steps", "8", "--mem-base", "7501",
                        "--runs", "1", "--warmups", "0", "--skip-realistic", "--skip-long",
                        "--recheck-baseline"]

    def make(self, entry, options=None):
        opts = options if options is not None else self.options
        if entry == "suite":
            sw = suite.SuiteSweep(suite.parse_args(["undervolt"] + opts), "undervolt")
            sw.stock_clock = 1900
        else:
            sw = uv.Sweep(uv.parse_args(opts))
        sw.peak_mv = 1080
        sw.base_clock = 1900
        sw.out.mkdir(parents=True, exist_ok=True)
        sw.tuned = True
        sw.log = Mock()
        sw.apply_tool = Mock()
        sw.check_power_limit = Mock()
        sw.verify_under_load = Mock(return_value={"volt_max": 1.08, "clock": 1900})
        if entry == "suite":
            sw.apply_step = Mock()
            sw.verify_step = Mock()
            sw.make_steps()
        else:
            sw.compute_step_mv()
        return sw

    def fake_request(self, sw, bad_step=None, bad_count=False, bad_qa=False, drift=0,
                     truncated_steps=(), prompt_tokens=None):
        def call(step, messages, max_tokens, workload, kind, ctx, idx, discarded):
            row = dict.fromkeys(uv.RUN_FIELDS, "")
            name = step["name"]
            row.update(step=name, step_pct=step["pct"], workload=workload, kind=kind,
                       context_target=ctx or "", run_index=idx, discarded=int(discarded),
                       wall_s=2.3, request_gpu_energy_j=100.0, request_cpu_package_energy_j=40.0,
                       output_tokens=10, decode_tok_s=100 + (drift if name == "baseline-check" else 0),
                       busy_samples=2, finish_reason="length", power_avg_w=100.0, draft_accept_rate=.95)
            if workload == "count":
                return row, "1\n3" if name == bad_step and bad_count else "1\n2\n3"
            if kind == "prefill":
                # intentional 1-token prefill: token limit is the design, not truncation
                if prompt_tokens is not None:
                    row["prompt_tokens"] = prompt_tokens
                row["reused"] = 0
                return row, "p"
            if workload in uv.REALISTIC_WORKLOADS:
                fr = "length" if name in truncated_steps else "stop"
                row["finish_reason"] = fr
                row["truncated"] = int(fr == "length")
                if prompt_tokens is not None:
                    row["prompt_tokens"] = prompt_tokens
                if workload == "code":
                    return row, "def f():\n    return 1\n"
                return row, "Some prose output."
            q = next(q for q in uv.KNOWN_ANSWERS if q["id"] == workload)
            if name == bad_step and bad_qa and workload == "qa_arith":
                return row, "392"
            return row, json.dumps(q["expected"]) if q["kind"] == "json" else str(q["expected"])
        sw.do_request = Mock(side_effect=call)

    def execute_step(self, sw, st):
        if isinstance(sw, suite.SuiteSweep):
            sw.run_step(st)
        else:
            sw.run_step(st, st["pct"] == 0)

    def steps_with_check(self, sw):
        if not isinstance(sw, suite.SuiteSweep):
            return sw.steps
        return sw.steps + [{"name": "baseline-check", "pct": 0, "mv": None, "kind": "uv_base"}]

    def read_summary(self, sw):
        sw.write_summary()
        name = "suite_summary.csv" if isinstance(sw, suite.SuiteSweep) else "undervolt_summary.csv"
        with (sw.out / name).open(newline="") as f:
            return list(csv.DictReader(f))

    def test_baseline_measured_first_with_all_order_modes(self):
        for mode in ("sequential", "random", "interleaved"):
            args = suite.parse_args(["undervolt", "--order", mode, "--steps", "5", "8", "10"])
            sw = suite.SuiteSweep(args, "undervolt")
            ordered = sw.order_steps(sw.make_steps())
            self.assertEqual(ordered[0]["name"], "baseline")
            self.assertEqual({s["name"] for s in ordered}, {"baseline", "uv5", "uv8", "uv10"})
        sw = suite.SuiteSweep(suite.parse_args(["undervolt", "--steps", "8", "--order", "interleaved"]), "undervolt")
        self.assertEqual([s["name"] for s in sw.order_steps(sw.make_steps())], ["baseline", "uv8"])

    def test_factory_reference_requires_detected_default_limit(self):
        sw = uv.Sweep(uv.parse_args(["--factory-baseline", "--outdir", self.tmp.name]))
        self.assertEqual(sw.a.mem_offset, 0)
        with patch.object(uv, "smi_query", return_value=[187, 187, 170, 210, 405]):
            sw.prepare_gpu()
        self.assertEqual(sw.a.power_limit, 170)
        with patch.object(uv, "smi_query", return_value=[187, 187]):
            with self.assertRaises(uv.StopSweep):
                sw.check_power_limit("start")

    def test_failed_qa_aborts_before_speed_and_marks_configuration_failed(self):
        for entry in ("suite", "standalone"):
            with self.subTest(entry=entry):
                sw = self.make(entry)
                self.fake_request(sw, bad_step="uv8", bad_qa=True)
                self.execute_step(sw, sw.steps[0])
                with self.assertRaisesRegex(uv.StopSweep, "known-answer failure"):
                    self.execute_step(sw, sw.steps[1])
                sw.record_failure("QA mismatch")
                sw.restore_ok = True
                self.assertFalse(any(r["step"] == "uv8" and r["workload"] == "count" for r in sw.rows))
                rows = self.read_summary(sw)
                failed = [r for r in rows if r["step"] == "uv8"]
                self.assertTrue(failed)
                self.assertTrue(all(r["step_status"] == "failed" and r["comparison_eligible"] == "0" for r in failed))

    def test_bad_count_aborts_and_suppresses_speed_comparison(self):
        for entry in ("suite", "standalone"):
            with self.subTest(entry=entry):
                sw = self.make(entry)
                self.fake_request(sw, bad_step="uv8", bad_count=True)
                self.execute_step(sw, sw.steps[0])
                with self.assertRaisesRegex(uv.StopSweep, "invalid counting sequence"):
                    self.execute_step(sw, sw.steps[1])
                sw.record_failure("invalid counting sequence")
                sw.restore_ok = True
                rows = self.read_summary(sw)
                count = next(r for r in rows if r["step"] == "uv8" and r["workload"] == "count")
                self.assertEqual(count["step_status"], "failed")
                self.assertEqual(count["decode_change_pct"], "")
                self.assertEqual(count["wall_s_median"], "2.3")

    def test_valid_complete_sweep_summarises_time_energy_and_qa(self):
        for entry in ("suite", "standalone"):
            with self.subTest(entry=entry):
                sw = self.make(entry)
                self.fake_request(sw)
                for st in self.steps_with_check(sw):
                    self.execute_step(sw, st)
                sw.restore_ok = True
                rows = self.read_summary(sw)
                count = next(r for r in rows if r["step"] == "uv8" and r["workload"] == "count")
                self.assertEqual(count["step_status"], "passed")
                self.assertEqual(count["comparison_eligible"], "1")
                self.assertEqual(count["request_gpu_energy_j_median"], "100.0")
                self.assertEqual(count["request_cpu_package_energy_j_n"], "1")
                qa = next(r for r in rows if r["step"] == "uv8" and r["workload"] == "qa_arith")
                self.assertEqual(qa["decode_tok_s_median"], "")
                self.assertEqual(qa["decode_change_pct"], "")
                self.assertEqual(qa["known_answer_pass"], "1/1")

    def test_drift_invalidates_comparisons_even_if_rows_ordered_differently(self):
        for entry in ("suite", "standalone"):
            sw = self.make(entry)
            self.fake_request(sw, drift=10)
            for st in self.steps_with_check(sw):
                self.execute_step(sw, st)
            sw.restore_ok = True
            rows = self.read_summary(sw)
            count = [r for r in rows if r["workload"] == "count"]
            self.assertEqual(len(count), 3)
            self.assertTrue(all(r["comparison_eligible"] == "0" and r["decode_change_pct"] == "" for r in count))

    def test_skip_correctness_cannot_pass_validity_gate(self):
        sw = self.make("suite")
        sw.a.skip_correctness = True
        self.fake_request(sw)
        for st in self.steps_with_check(sw):
            self.execute_step(sw, st)
        sw.restore_ok = True
        self.assertTrue(all(r["step_status"] == "unverified" and r["comparison_eligible"] == "0"
                            for r in self.read_summary(sw)))

    def test_recovery_resets_memory_and_checks_exit_status(self):
        for entry in ("suite", "standalone"):
            sw = self.make(entry)
            sw.tool = "fake-tool"
            with patch.object(uv, "run_cmd", return_value=(0, "reset")) as cmd:
                self.assertTrue(sw.restore("done"))
                cmd.assert_called_with(["fake-tool", "--mem-offset", "0", "--no-persist"], timeout=120)
                sw.check_power_limit.assert_called_with("after restore")
            sw = self.make(entry)
            with patch.object(uv, "run_cmd", return_value=(1, "failed")):
                self.assertFalse(sw.restore("error"))
                self.assertFalse(sw.restore("retry"))

    def test_real_request_path_records_elapsed_time_and_energy(self):
        sw = self.make("standalone")
        sw.strata = Mock()
        sw.strata.chat.return_value = {"id": "request-1", "choices": [
            {"message": {"content": "1\n2\n3"}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 10, "prompt_tokens": 35}}
        sw.strata.metrics.return_value = {"requests": [
            {"request_id": "request-1", "output_tokens": 10, "decode_tok_s": 100, "decode_ms": 100}]}
        sampler = Mock()
        sampler.error = None
        sampler.rows = [{"monotonic_s": t, "t": 1234 + t, "temp_c": 65,
                         "power_w": power, "cpu_pkg_power_w": 20, "core_load_pct": load,
                         "clock_mhz": 1900, "mem_clock_real_mhz": 2000}
                        for t, power, load in [(0, 10, 0), (1, 100, 100), (2, 10, 0), (3, 999, 100)]]
        with patch.object(uv, "Sampler", return_value=sampler), \
                patch.object(uv.time, "monotonic", side_effect=[0, 2]), \
                patch.object(uv.time, "sleep"):
            row, answer = sw.do_request(sw.steps[0], [], 10, "count", "decode", None, 1, False)
        self.assertEqual(row["wall_s"], 2)
        self.assertEqual(row["request_gpu_energy_j"], 110)
        self.assertEqual(row["request_cpu_package_energy_j"], 40)
        self.assertEqual(row["power_avg_w"], 100)
        self.assertEqual(row["request_telemetry_samples"], 3)
        self.assertEqual(row["decode_tok_s"], 100)
        self.assertEqual(answer, "1\n2\n3")
        self.assertTrue(Path(row["telemetry_file"]).exists())

    def test_failed_recovery_suppresses_all_comparisons(self):
        sw = self.make("suite")
        self.fake_request(sw)
        for st in self.steps_with_check(sw):
            self.execute_step(sw, st)
        sw.restore_ok = False
        rows = self.read_summary(sw)
        self.assertTrue(all(r["comparison_eligible"] == "0" and
                            r["recovery_status"] == "failed-or-unverified" for r in rows))

    def test_failed_lock_release_cannot_report_recovery_success(self):
        sw = self.make("suite")
        sw.locked = True
        with patch.object(uv, "run_cmd", side_effect=[(1, "lock failed"), (0, "curve reset")]):
            self.assertFalse(sw.restore("done"))

    # ---- FIX 1 / FIX 2 regression tests (simulated API; no GPU touched)

    def base_opts(self, extra):
        return ["--outdir", self.tmp.name, "--steps", "8", "--mem-base", "7501",
                "--runs", "1", "--warmups", "0", "--recheck-baseline"] + extra

    def run_sweep(self, entry, opts, truncated_steps=(), prompt_tokens=None):
        sw = self.make(entry, opts)
        self.fake_request(sw, truncated_steps=truncated_steps, prompt_tokens=prompt_tokens)
        for st in self.steps_with_check(sw):
            self.execute_step(sw, st)
        sw.restore_ok = True
        return sw

    def test_truncated_code_response_is_flagged(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--realistic-runs", "1", "--skip-long"]),
                            truncated_steps={"baseline", "uv8", "baseline-check"})
        rows = self.read_summary(sw)
        code = [r for r in rows if r["workload"] == "code"]
        self.assertTrue(code)
        self.assertTrue(all(r["task_completion"] == "truncated" for r in code))
        self.assertTrue(all(r["truncated_runs"] == "1/1" for r in code))
        self.assertTrue(all(r["comparison_eligible"] == "0" for r in code))
        self.assertTrue(all(r["decode_change_pct"] == "" for r in code))
        self.assertTrue(any("truncated realistic output" in r["flags"] for r in code))
        self.assertTrue(all(r["wall_s_median"] == "2.3" for r in code))  # raw data preserved
        raw = [r for r in sw.rows if r["workload"] == "code"]
        self.assertTrue(raw and all(str(r["truncated"]) == "1" for r in raw))
        # the real do_request records a static ast.parse result for generated code
        sw2 = self.make("standalone", self.base_opts(["--skip-realistic", "--skip-long"]))
        sw2.strata = Mock()
        sw2.strata.chat.return_value = {
            "id": "r2", "choices": [{"message": {"content": "def f(:\n"}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 5, "prompt_tokens": 20}}
        sw2.strata.metrics.return_value = {"requests": [
            {"request_id": "r2", "output_tokens": 5, "decode_tok_s": 100, "decode_ms": 50}]}
        sampler = Mock()
        sampler.error = None
        sampler.rows = [{"monotonic_s": t, "t": 1234 + t, "temp_c": 65, "power_w": 100,
                         "cpu_pkg_power_w": 20, "core_load_pct": 100, "clock_mhz": 1900,
                         "mem_clock_real_mhz": 2000} for t in (0, 1, 2)]
        with patch.object(uv, "Sampler", return_value=sampler), \
                patch.object(uv.time, "monotonic", side_effect=[0, 2]), \
                patch.object(uv.time, "sleep"):
            row, _ = sw2.do_request(sw2.steps[0], [], 10, "code", "decode", None, 1, False)
        self.assertEqual(row["truncated"], 1)
        self.assertEqual(row["code_syntax_ok"], 0)

    def test_truncated_prose_response_is_flagged(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--realistic-runs", "1", "--skip-long"]),
                            truncated_steps={"uv8"})
        rows = self.read_summary(sw)
        prose = [r for r in rows if r["workload"] == "prose" and r["step"] == "uv8"]
        self.assertTrue(prose)
        self.assertEqual(prose[0]["task_completion"], "truncated")
        self.assertEqual(prose[0]["truncated_runs"], "1/1")
        self.assertEqual(prose[0]["comparison_eligible"], "0")

    def test_truncated_longctx_decode_response_is_flagged(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--skip-realistic", "--contexts", "4096",
                                            "--long-runs", "1"]),
                            truncated_steps={"baseline", "uv8", "baseline-check"})
        rows = self.read_summary(sw)
        dec = [r for r in rows if r["workload"] == "longctx_decode"]
        self.assertTrue(dec)
        self.assertTrue(all(r["task_completion"] == "truncated" for r in dec))
        self.assertTrue(all(r["comparison_eligible"] == "0" for r in dec))

    def test_truncated_candidate_comparison_ineligible(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--realistic-runs", "1", "--skip-long"]),
                            truncated_steps={"uv8"})
        rows = self.read_summary(sw)
        cand = next(r for r in rows if r["workload"] == "code" and r["step"] == "uv8")
        base = next(r for r in rows if r["workload"] == "code" and r["step"] == "baseline")
        self.assertEqual(cand["comparison_eligible"], "0")
        self.assertEqual(cand["decode_change_pct"], "")
        self.assertEqual(base["comparison_eligible"], "1")
        self.assertEqual(base["task_completion"], "completed-unverified")

    def test_truncated_baseline_blocks_candidate_claims(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--realistic-runs", "1", "--skip-long"]),
                            truncated_steps={"baseline"})
        rows = self.read_summary(sw)
        cand = next(r for r in rows if r["workload"] == "code" and r["step"] == "uv8")
        self.assertEqual(cand["comparison_eligible"], "0")
        self.assertIn("truncated reference output", cand["flags"])
        self.assertEqual(cand["wall_s_median"], "2.3")  # raw measurement kept

    def test_count_token_limit_stays_valid(self):
        sw = self.run_sweep("standalone", self.base_opts(["--skip-realistic", "--skip-long"]))
        rows = self.read_summary(sw)
        count = next(r for r in rows if r["workload"] == "count" and r["step"] == "uv8")
        self.assertEqual(count["task_completion"], "verified")
        self.assertEqual(count["truncated_runs"], "")
        self.assertEqual(count["comparison_eligible"], "1")
        raw = [r for r in sw.rows if r["workload"] == "count"]
        self.assertTrue(all(str(r["truncated"]) == "" for r in raw))

    def test_prefill_one_token_stays_valid(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--skip-realistic", "--contexts", "4096",
                                            "--long-runs", "1"]),
                            prompt_tokens=4000)   # within tolerance; the mismatch gate is tested separately
        rows = self.read_summary(sw)
        pre = next(r for r in rows if r["workload"] == "longctx_prefill" and r["step"] == "uv8")
        self.assertEqual(pre["task_completion"], "not-applicable")
        self.assertEqual(pre["truncated_runs"], "")
        self.assertEqual(pre["comparison_eligible"], "1")
        raw = [r for r in sw.rows if r["workload"] == "longctx_prefill"]
        self.assertTrue(all(str(r["truncated"]) == "" for r in raw))

    def test_stop_is_not_declared_correct(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--realistic-runs", "1", "--skip-long"]))
        rows = self.read_summary(sw)
        prose = [r for r in rows if r["workload"] == "prose"]
        self.assertTrue(prose)
        self.assertTrue(all(r["task_completion"] == "completed-unverified" for r in prose))
        self.assertTrue(all(r["task_completion"] != "verified" for r in prose))

    def test_actual_prompt_tokens_in_summary(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--skip-realistic", "--contexts", "4096",
                                            "--long-runs", "1"]),
                            prompt_tokens=2587)
        rows = self.read_summary(sw)
        dec = next(r for r in rows if r["workload"] == "longctx_decode" and r["step"] == "uv8")
        pre = next(r for r in rows if r["workload"] == "longctx_prefill" and r["step"] == "uv8")
        self.assertEqual(dec["prompt_tokens_min"], "2587")
        self.assertEqual(dec["prompt_tokens_median"], "2587")
        self.assertEqual(dec["prompt_tokens_max"], "2587")
        # cold prefill = nothing reused; reported on the prefill row
        self.assertEqual(pre["prefill_cache_state"], "cold")

    def test_context_mismatch_flag(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--skip-realistic", "--contexts", "4096",
                                            "--long-runs", "1"]),
                            prompt_tokens=2587)
        rows = self.read_summary(sw)
        dec = next(r for r in rows if r["workload"] == "longctx_decode" and r["step"] == "uv8")
        self.assertEqual(dec["context_mismatch"], "1")
        self.assertEqual(float(dec["context_diff_pct"]), -36.8)
        self.assertEqual(dec["comparison_eligible"], "0")
        self.assertTrue(any("context mismatch >10% vs target" in f for f in dec["flags"].split("; ")))
        self.assertEqual(dec["wall_s_median"], "2.3")  # raw data kept, comparison diagnostic

    def test_context_within_tolerance_no_flag(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--skip-realistic", "--contexts", "4096",
                                            "--long-runs", "1"]),
                            prompt_tokens=4000)
        rows = self.read_summary(sw)
        dec = next(r for r in rows if r["workload"] == "longctx_decode" and r["step"] == "uv8")
        self.assertEqual(dec["context_mismatch"], "0")
        self.assertEqual(dec["comparison_eligible"], "1")
        self.assertEqual(float(dec["context_diff_pct"]), -2.3)

    def test_missing_token_info_is_not_zero(self):
        sw = self.run_sweep("standalone",
                            self.base_opts(["--skip-realistic", "--contexts", "4096",
                                            "--long-runs", "1"]))
        rows = self.read_summary(sw)
        dec = next(r for r in rows if r["workload"] == "longctx_decode" and r["step"] == "uv8")
        self.assertEqual(dec["prompt_tokens_min"], "")
        self.assertEqual(dec["prompt_tokens_median"], "")
        self.assertEqual(dec["prompt_tokens_max"], "")
        self.assertEqual(dec["context_mismatch"], "")
        self.assertEqual(dec["prefill_cache_state"], "unknown")
        self.assertTrue(any("prompt token counts unavailable" in f
                            for f in dec["flags"].split("; ")))

    def test_both_entry_points_produce_new_fields(self):
        new_cols = ["truncated_runs", "task_completion", "code_syntax_pass",
                    "prompt_tokens_min", "prompt_tokens_median", "prompt_tokens_max",
                    "prompt_reused_max", "prefill_cache_state", "context_diff_pct",
                    "context_mismatch"]
        for entry in ("suite", "standalone"):
            with self.subTest(entry=entry):
                sw = self.run_sweep(entry,
                                    self.base_opts(["--skip-realistic", "--contexts", "4096",
                                                   "--long-runs", "1"]),
                                    prompt_tokens=2587)
                rows = self.read_summary(sw)
                for col in new_cols:
                    self.assertIn(col, rows[0])
                raw = [r for r in sw.rows if r["workload"] == "longctx_decode"]
                self.assertTrue(raw)
                for r in raw:
                    self.assertIn("truncated", r)
                    self.assertIn("code_syntax_ok", r)

    def test_recovery_and_correctness_behaviour_unchanged(self):
        sw = self.run_sweep("suite", self.options)
        rows = self.read_summary(sw)
        count = next(r for r in rows if r["workload"] == "count")
        qa = next(r for r in rows if r["workload"] == "qa_arith")
        self.assertEqual(count["step_status"], "passed")
        self.assertEqual(count["comparison_eligible"], "1")
        self.assertEqual(qa["known_answer_pass"], "1/1")
        self.assertEqual(count["recovery_status"], "command-and-power-checked")
        self.assertEqual(count["task_completion"], "verified")

    def test_realistic_tokens_override_works(self):
        self.assertEqual(uv.parse_args([]).realistic_tokens, 2000)
        self.assertEqual(uv.parse_args(["--realistic-tokens", "3000"]).realistic_tokens, 3000)
        self.assertEqual(suite.parse_args(["undervolt"]).realistic_tokens, 2000)
        self.assertEqual(suite.parse_args(["undervolt", "--realistic-tokens", "3000"])
                         .realistic_tokens, 3000)

    # Independent review: negative-path reporting must agree with raw evidence.
    def test_failed_and_skipped_checks_never_claim_verified(self):
        for entry in ("suite", "standalone"):
            for bad in ("count", "qa", "skip"):
                with self.subTest(entry=entry, bad=bad):
                    opts = self.options + (["--skip-correctness"] if bad == "skip" else [])
                    sw = self.make(entry, opts)
                    self.fake_request(sw, bad_step="uv8", bad_count=bad == "count", bad_qa=bad == "qa")
                    for step in self.steps_with_check(sw):
                        try:
                            self.execute_step(sw, step)
                        except uv.StopSweep as exc:
                            sw.record_failure(str(exc))
                            break
                    sw.restore_ok = True
                    workload = "qa_arith" if bad == "qa" else "count"
                    row = next(r for r in self.read_summary(sw) if r["step"] == "uv8" and r["workload"] == workload)
                    self.assertEqual(row["task_completion"], "unverified" if bad == "skip" else "failed")
                    self.assertEqual(row["comparison_eligible"], "0")

    def test_context_reference_mismatch_or_missing_blocks_candidate(self):
        for entry in ("suite", "standalone"):
            for ref in ("baseline", "baseline-check"):
                for token_count in (2587, ""):
                    with self.subTest(entry=entry, ref=ref, token_count=token_count):
                        sw = self.run_sweep(entry, self.base_opts(["--skip-realistic", "--contexts", "4096"]),
                                            prompt_tokens=4000)
                        for r in sw.rows:
                            if r["step"] == ref and r["workload"].startswith("longctx"):
                                r["prompt_tokens"] = token_count
                        rows = self.read_summary(sw)
                        for r in rows:
                            if r["workload"].startswith("longctx"):
                                self.assertEqual(r["comparison_eligible"], "0")
                            if r["workload"] == "count":
                                self.assertEqual(r["comparison_eligible"], "1")

    def test_partial_context_evidence_and_mixed_cache(self):
        for entry in ("suite", "standalone"):
            sw = self.run_sweep(entry, self.base_opts(["--skip-realistic", "--contexts", "4096", "--long-runs", "2"]),
                                prompt_tokens=4000)
            for r in sw.rows:
                if r["step"] == "uv8" and r["workload"] == "longctx_prefill" and r["run_index"] == 2:
                    r["prompt_tokens"] = ""
                    r["reused"] = 300
            row = next(r for r in self.read_summary(sw) if r["step"] == "uv8" and r["workload"] == "longctx_prefill")
            self.assertEqual(row["prompt_tokens_n"], "1")
            self.assertEqual(row["prompt_tokens_min"], "4000")
            self.assertEqual(row["context_mismatch"], "")
            self.assertEqual(row["prefill_cache_state"], "mixed")
            self.assertEqual(row["comparison_eligible"], "0")

    def test_context_cache_mismatch_is_diagnostic(self):
        for entry in ("suite", "standalone"):
            sw = self.run_sweep(entry, self.base_opts(["--skip-realistic", "--contexts", "4096"]),
                                prompt_tokens=4000)
            for r in sw.rows:
                if r["step"] == "uv8" and r["workload"] == "longctx_prefill":
                    r["reused"] = 100
                    r["prompt_read"] = 3900
            row = next(r for r in self.read_summary(sw) if r["step"] == "uv8" and r["workload"] == "longctx_prefill")
            self.assertEqual(row["prefill_cache_state"], "cached")
            self.assertEqual(float(row["prompt_read_median"]), 3900)
            self.assertEqual(row["comparison_eligible"], "0")
            self.assertIn("inconsistent context cache state", row["flags"])

    def test_fenced_python_static_check(self):
        self.assertTrue(uv.generated_python_syntax_ok("```python\nprint(1)\n```"))
        self.assertTrue(uv.generated_python_syntax_ok("```python\r\nprint(1)\r\n```"))
        self.assertTrue(uv.generated_python_syntax_ok("def f():\n    return 1"))
        self.assertFalse(uv.generated_python_syntax_ok("```python\nprint(1)"))
        self.assertFalse(uv.generated_python_syntax_ok("```python\nprint(\n```"))
        self.assertFalse(uv.generated_python_syntax_ok(""))

    def test_invalid_code_and_unknown_termination_block_comparisons(self):
        for entry in ("suite", "standalone"):
            sw = self.run_sweep(entry, self.base_opts(["--skip-long", "--realistic-runs", "1"]))
            for r in sw.rows:
                if r["step"] == "uv8" and r["workload"] == "code":
                    r["code_syntax_ok"] = 0
                if r["step"] == "baseline" and r["workload"] == "prose":
                    r["finish_reason"] = ""
            rows = self.read_summary(sw)
            code = next(r for r in rows if r["step"] == "uv8" and r["workload"] == "code")
            self.assertEqual(code["task_completion"], "invalid-code")
            self.assertEqual(code["comparison_eligible"], "0")
            prose = [r for r in rows if r["workload"] == "prose"]
            self.assertTrue(all(r["comparison_eligible"] == "0" for r in prose))
            self.assertEqual(next(r for r in prose if r["step"] == "baseline")["task_completion"], "termination-unverified")

    def test_missing_context_counts_are_not_eligible(self):
        for entry in ("suite", "standalone"):
            sw = self.run_sweep(entry, self.base_opts(["--skip-realistic", "--contexts", "4096"]))
            rows = [r for r in self.read_summary(sw) if r["workload"].startswith("longctx")]
            self.assertTrue(rows)
            self.assertTrue(all(r["context_mismatch"] == "" and r["comparison_eligible"] == "0" for r in rows))



if __name__ == "__main__":
    unittest.main()
