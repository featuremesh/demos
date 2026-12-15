-- benchmarks/2-performance/1-batch/3-tpc_ds/solutions_duckdb.slt#052.tpcds_dsdgen_q52_store_sales_d_year_duckdb
/* SQL */
SELECT dt.d_year, item.i_brand_id AS brand_id, item.i_brand AS brand, SUM(ss_ext_sales_price) AS ext_price FROM tpcds.date_dim AS dt, tpcds.store_sales, tpcds.item WHERE dt.d_date_sk = store_sales.ss_sold_date_sk AND store_sales.ss_item_sk = item.i_item_sk AND item.i_manager_id = 1 AND dt.d_moy = 11 AND dt.d_year = 2000 GROUP BY dt.d_year, item.i_brand, item.i_brand_id ORDER BY dt.d_year, ext_price DESC, brand_id LIMIT 100;
