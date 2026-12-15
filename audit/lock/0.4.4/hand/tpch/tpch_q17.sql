-- benchmarks/2-performance/1-batch/1-tpc_h/solutions_duckdb.slt#017.tpch_dbgen_q17_small_quantity_duckdb
SELECT sum(l_extendedprice) / 7.0 AS avg_yearly FROM lineitem, part WHERE p_partkey = l_partkey AND p_brand = 'Brand#23' AND p_container = 'MED BOX' AND l_quantity < ( SELECT 0.2 * avg(l_quantity) FROM lineitem WHERE l_partkey = p_partkey)
LIMIT 20;
