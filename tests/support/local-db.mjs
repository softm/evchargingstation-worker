// Execute the production SQL and atomic batch contract on in-memory SQLite.
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
export function localDb(file='migrations/0001_status.sql'){
  const sql=new DatabaseSync(':memory:');
  sql.exec(readFileSync(file,'utf8'));
  let queries=0;
  function stmt(text,params=[]){
    const statement=sql.prepare(text);
    return {
      bind(...values){return stmt(text,values)},
      first(){queries++;return statement.get(...params)??null},
      all(){queries++;return {results:statement.all(...params)}},
      run(){queries++;return statement.run(...params)}
    };
  }
  return {sql,prepare:stmt,get queries(){return queries},
    batch(batch){
      sql.exec('BEGIN');
      try {const result=batch.map(s=>s.run());sql.exec('COMMIT');return result}
      catch(e){sql.exec('ROLLBACK');throw e}
    }};
}
