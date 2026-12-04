-- Runs once when the PostgreSQL container is first created.
-- The warehouse database "imari" is created by POSTGRES_DB; here we add the
-- source system's database. Two databases on one server mirrors real life:
-- the operational system and the warehouse are separate, and the pipeline
-- copies data from one to the other.
CREATE DATABASE returns OWNER imari;
