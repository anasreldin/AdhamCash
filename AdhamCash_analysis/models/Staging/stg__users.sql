
{{ config(materialized='table') }} 

select * from {{ source('AdhamCash', 'users') }}