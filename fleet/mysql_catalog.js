// Run inside the existing application container; no credentials are printed.
(async()=>{
 let connection;
 try {
  const {createRequire}=require('module');
  const localRequire=createRequire(Buffer.from('__PACKAGE_JSON_B64__','base64').toString('utf8'));
  const mysql=localRequire('mysql2/promise');
  const queries=JSON.parse(Buffer.from('__QUERIES_B64__','base64').toString('utf8'));
  connection=await mysql.createConnection({host:process.env.DATABASE_HOST||process.env.DB_HOST,port:Number(process.env.DATABASE_PORT||process.env.DB_PORT||3306),user:process.env.DATABASE_USERNAME||process.env.DB_USER,database:process.env.DATABASE_NAME||process.env.DB_NAME,password:process.env.DATABASE_PASSWORD||process.env.DB_PASSWORD,connectTimeout:8000});
  await connection.query('SET SESSION TRANSACTION READ ONLY');await connection.beginTransaction();
  const result={format:1,engine:'MySQL'};
  for(const [key,query] of Object.entries(queries)){const [rows]=await connection.query(query);result[key]=rows;}
  await connection.commit();
  result.columns.forEach(c=>c.nullable=Boolean(c.nullable));
  for(const kind of ['constraints','indexes']){
   const groups=new Map();
   for(const r of result[kind]){
    const key=[r.schema,r.table,r.name].join('\0');
    if(!groups.has(key))groups.set(key,{schema:r.schema,table:r.table,name:r.name,columns:[],...(kind==='constraints'?{type:r.type,target_schema:r.target_schema,target_table:r.target_table,target_columns:[]}:{unique:Boolean(r.unique),primary:Boolean(r.primary),has_expression:false,has_predicate:false})});
    const n=groups.get(key);if(r.column!==null)n.columns.push(r.column);else if(kind==='indexes')n.has_expression=true;
    if(kind==='constraints'&&r.target_column!==null)n.target_columns.push(r.target_column);
   }
   result[kind]=[...groups.values()];
  }
  result.routines=result.routines.map(r=>({schema:r.schema,name:r.name,type:r.type,arguments:'',returns:r.returns_type}));
  console.log(JSON.stringify(result));
 } catch(e){console.error('schema_catalog_export_failed');process.exitCode=2;}
 finally{if(connection)await connection.end();}
})();
