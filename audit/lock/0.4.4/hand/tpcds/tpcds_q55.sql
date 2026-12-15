-- benchmarks/2-performance/1-batch/3-tpc_ds/solutions_duckdb.slt#055.tpcds_dsdgen_q55_store_sales_brand_id_duckdb
/* SQL */
SELECT i_brand_id AS brand_id, i_brand AS brand, SUM(ss_ext_sales_price) AS ext_price FROM tpcds.date_dim, tpcds.store_sales, tpcds.item WHERE d_date_sk = ss_sold_date_sk AND ss_item_sk = i_item_sk AND i_manager_id = 28 AND d_moy = 11 AND d_year = 1999 GROUP BY i_brand, i_brand_id ORDER BY ext_price DESC, i_brand_id LIMIT 100;
