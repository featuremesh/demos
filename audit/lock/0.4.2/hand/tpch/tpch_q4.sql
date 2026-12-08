-- benchmarks/2-performance/1-batch/1-tpc_h/solutions_duckdb.slt#004.tpch_dbgen_q4_order_priority_duckdb
SELECT o_orderpriority, COUNT() AS order_count FROM orders WHERE o_orderdate >= CAST('1993-07-01' AS date) AND o_orderdate < CAST('1993-10-01' AS date) AND EXISTS ( SELECT * FROM lineitem WHERE l_orderkey = o_orderkey AND l_commitdate < l_receiptdate) GROUP BY (o_orderpriority) ORDER BY o_orderpriority
LIMIT 20;
