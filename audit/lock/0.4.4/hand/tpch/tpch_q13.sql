-- benchmarks/2-performance/1-batch/1-tpc_h/solutions_duckdb.slt#013.tpch_dbgen_q13_customer_distribution_duckdb
SELECT c_count, COUNT() AS custdist FROM ( SELECT c_custkey, count(o_orderkey) FROM customer LEFT OUTER JOIN orders ON c_custkey = o_custkey AND o_comment NOT LIKE '%special%requests%' GROUP BY (c_custkey)) AS c_orders (c_custkey, c_count) GROUP BY (c_count) ORDER BY custdist DESC, c_count DESC
LIMIT 20;
