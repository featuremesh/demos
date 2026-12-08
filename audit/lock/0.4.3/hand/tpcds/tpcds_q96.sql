-- benchmarks/2-performance/1-batch/3-tpc_ds/solutions_duckdb.slt#096.tpcds_dsdgen_q96_store_sales_count_duckdb
/* SQL */
SELECT COUNT(*) AS sale_count FROM tpcds.store_sales, tpcds.household_demographics, tpcds.time_dim, tpcds.store WHERE ss_sold_time_sk = time_dim.t_time_sk AND ss_hdemo_sk = household_demographics.hd_demo_sk AND ss_store_sk = s_store_sk AND time_dim.t_hour = 20 AND time_dim.t_minute >= 30 AND household_demographics.hd_dep_count = 7 AND store.s_store_name = 'ese' ORDER BY COUNT(*) LIMIT 100;
