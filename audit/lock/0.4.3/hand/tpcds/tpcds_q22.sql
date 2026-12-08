-- benchmarks/2-performance/1-batch/3-tpc_ds/solutions_duckdb.slt#022.tpcds_dsdgen_q22_inventory_i_product_name_duckdb
/* SQL */
SELECT i_product_name, i_brand, i_class, i_category, AVG(inv_quantity_on_hand) AS qoh FROM tpcds.inventory, tpcds.date_dim, tpcds.item WHERE inv_date_sk = d_date_sk AND inv_item_sk = i_item_sk AND d_month_seq BETWEEN 1200 AND 1200 + 11 GROUP BY ROLLUP (i_product_name, i_brand, i_class, i_category) ORDER BY qoh NULLS FIRST, i_product_name NULLS FIRST, i_brand NULLS FIRST, i_class NULLS FIRST, i_category NULLS FIRST LIMIT 100;
