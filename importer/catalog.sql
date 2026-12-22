-- Metadata only: no user rows, defaults, expressions, SQL bodies or comments.
WITH namespaces AS (
 SELECT oid,nspname FROM pg_namespace
 WHERE nspname=ANY(string_to_array(coalesce(nullif(current_setting('symbroute.schemas',true),''),'public'),','))
), relations AS (
 SELECT c.oid,n.nspname AS schema,c.relname AS name,c.relkind
 FROM pg_class c JOIN namespaces n ON n.oid=c.relnamespace
 WHERE c.relkind IN ('r','p','v','m')
)
SELECT jsonb_build_object(
 'format',1,
 'tables',coalesce((SELECT jsonb_agg(jsonb_build_object('schema',r.schema,'name',r.name,'type',CASE r.relkind WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized_view' ELSE 'table' END) ORDER BY r.schema,r.name) FROM relations r),'[]'::jsonb),
 'columns',coalesce((SELECT jsonb_agg(jsonb_build_object('schema',r.schema,'table',r.name,'name',a.attname,'data_type',format_type(a.atttypid,a.atttypmod),'nullable',NOT a.attnotnull,'position',a.attnum) ORDER BY r.schema,r.name,a.attnum) FROM relations r JOIN pg_attribute a ON a.attrelid=r.oid WHERE a.attnum>0 AND NOT a.attisdropped),'[]'::jsonb),
 'constraints',coalesce((SELECT jsonb_agg(jsonb_build_object('schema',r.schema,'table',r.name,'name',c.conname,'type',c.contype,'columns',ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num,ord) JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num ORDER BY k.ord),'target_schema',tn.nspname,'target_table',tc.relname,'target_columns',ARRAY(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY AS k(num,ord) JOIN pg_attribute a ON a.attrelid=c.confrelid AND a.attnum=k.num ORDER BY k.ord)) ORDER BY r.schema,r.name,c.conname) FROM relations r JOIN pg_constraint c ON c.conrelid=r.oid LEFT JOIN pg_class tc ON tc.oid=c.confrelid LEFT JOIN pg_namespace tn ON tn.oid=tc.relnamespace WHERE c.contype IN ('p','u','f','c','x')),'[]'::jsonb),
 'indexes',coalesce((SELECT jsonb_agg(jsonb_build_object('schema',r.schema,'table',r.name,'name',ic.relname,'unique',i.indisunique,'primary',i.indisprimary,'columns',ARRAY(SELECT a.attname FROM unnest(i.indkey::smallint[]) WITH ORDINALITY AS k(num,ord) JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num WHERE k.num>0 ORDER BY k.ord),'has_expression',i.indexprs IS NOT NULL,'has_predicate',i.indpred IS NOT NULL) ORDER BY r.schema,r.name,ic.relname) FROM relations r JOIN pg_index i ON i.indrelid=r.oid JOIN pg_class ic ON ic.oid=i.indexrelid),'[]'::jsonb),
 'routines',coalesce((SELECT jsonb_agg(jsonb_build_object('schema',n.nspname,'name',p.proname,'arguments',pg_get_function_identity_arguments(p.oid),'returns',pg_get_function_result(p.oid),'type',CASE p.prokind WHEN 'p' THEN 'procedure' ELSE 'function' END) ORDER BY n.nspname,p.proname,p.oid) FROM pg_proc p JOIN namespaces n ON n.oid=p.pronamespace WHERE p.prokind IN ('f','p') AND NOT EXISTS(SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid AND d.deptype='e')),'[]'::jsonb)
);
