-- benchmarks/2-performance/1-batch/3-tpc_ds/solutions_duckdb.slt#042.tpcds_dsdgen_q42_store_sales_d_year_duckdb
/* SQL */
SELECT dt.d_year, item.i_category_id, item.i_category, SUM(ss_ext_sales_price) AS sum_ext_sales_price FROM tpcds.date_dim AS dt, tpcds.store_sales, tpcds.item WHERE dt.d_date_sk = store_sales.ss_sold_date_sk AND store_sales.ss_item_sk = item.i_item_sk AND item.i_manager_id = 1 AND dt.d_moy = 11 AND dt.d_year = 2000 GROUP BY dt.d_year, item.i_category_id, item.i_category ORDER BY SUM(ss_ext_sales_price) DESC, dt.d_year, item.i_category_id, item.i_category LIMIT 100;
