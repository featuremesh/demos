-- benchmarks/2-performance/1-batch/1-tpc_h/solutions_duckdb.slt#006.tpch_dbgen_q6_forecasting_revenue_duckdb
SELECT sum(l_extendedprice * l_discount) AS revenue FROM lineitem WHERE l_shipdate >= CAST('1994-01-01' AS date) AND l_shipdate < CAST('1995-01-01' AS date) AND l_discount BETWEEN 0.05 AND 0.07 AND l_quantity < 24
LIMIT 20;
