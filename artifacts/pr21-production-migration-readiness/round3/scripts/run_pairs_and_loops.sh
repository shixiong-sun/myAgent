#!/bin/bash
# 第三轮：成对组合 + 重复稳定性（D2 20x / D8 10x）
set -u
cd /Users/sunchangpeng/myAgent-pr21
export PYTHONPATH=src
PY=.venv/bin/python
LOG=/Users/sunchangpeng/.hermes/cache/scratch/pr21/round3/logs

echo "=== 13a pairwise: B5 alone ==="
$PY -m pytest tests/unit_tests/test_b5_reliability.py -q > $LOG/13a_pair_b5_alone.txt 2>&1; echo "exit=$?" >> $LOG/13a_pair_b5_alone.txt
tail -1 $LOG/13a_pair_b5_alone.txt

echo "=== 13b pairwise: B5 + notifier_summary ==="
$PY -m pytest tests/unit_tests/test_b5_reliability.py tests/unit_tests/test_notifier_summary.py -q > $LOG/13b_pair_b5_notifier_summary.txt 2>&1; echo "exit=$?" >> $LOG/13b_pair_b5_notifier_summary.txt
tail -1 $LOG/13b_pair_b5_notifier_summary.txt

echo "=== 13c pairwise: B5 + phase3_review_validation ==="
$PY -m pytest tests/unit_tests/test_b5_reliability.py tests/unit_tests/test_phase3_review_validation.py -q > $LOG/13c_pair_b5_phase3_review_validation.txt 2>&1; echo "exit=$?" >> $LOG/13c_pair_b5_phase3_review_validation.txt
tail -1 $LOG/13c_pair_b5_phase3_review_validation.txt

echo "=== 13d pairwise: B5 + phase3_runtime_invariants ==="
$PY -m pytest tests/unit_tests/test_b5_reliability.py tests/unit_tests/test_phase3_runtime_invariants.py -q > $LOG/13d_pair_b5_phase3_runtime_invariants.txt 2>&1; echo "exit=$?" >> $LOG/13d_pair_b5_phase3_runtime_invariants.txt
tail -1 $LOG/13d_pair_b5_phase3_runtime_invariants.txt

echo "=== 13e pairwise: B5 + result_outbox::persist_failure_blocks_send ==="
$PY -m pytest tests/unit_tests/test_b5_reliability.py "tests/unit_tests/test_result_outbox.py::test_persist_failure_blocks_send" -q > $LOG/13e_pair_b5_outbox_persist.txt 2>&1; echo "exit=$?" >> $LOG/13e_pair_b5_outbox_persist.txt
tail -1 $LOG/13e_pair_b5_outbox_persist.txt

echo "=== 14 D2 20x ==="
: > $LOG/14_d2_test_20x.txt
for i in $(seq 1 20); do
  out=$($PY -m pytest tests/unit_tests/test_b5_reliability.py::test_startup_fails_in_production_without_enabled_agent -q 2>&1)
  code=$?
  line=$(echo "$out" | tail -1)
  echo "run $i/20: exit=$code result=$line" >> $LOG/14_d2_test_20x.txt
done
cat $LOG/14_d2_test_20x.txt | tail -5
echo "PASS_COUNT=$(grep -c 'exit=0 result=.*1 passed' $LOG/14_d2_test_20x.txt)" >> $LOG/14_d2_test_20x.txt
tail -1 $LOG/14_d2_test_20x.txt

echo "=== 15 B5 10x ==="
: > $LOG/15_b5_10x.txt
for i in $(seq 1 10); do
  out=$($PY -m pytest tests/unit_tests/test_b5_reliability.py -q 2>&1)
  code=$?
  line=$(echo "$out" | tail -1)
  echo "run $i/10: exit=$code result=$line" >> $LOG/15_b5_10x.txt
done
echo "PASS_COUNT=$(grep -c 'exit=0 result=.*8 passed' $LOG/15_b5_10x.txt)" >> $LOG/15_b5_10x.txt
cat $LOG/15_b5_10x.txt | tail -4
