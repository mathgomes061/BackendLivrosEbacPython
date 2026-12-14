import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager

import redis.asyncio as redis
from celery.result import AsyncResult
from dotenv import load_dotenv
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Query,
)
from fastapi.security import (
    HTTPBasic,
    HTTPBasicCredentials,
)
from pydantic import (
    BaseModel,
    Field,
)
from redis.exceptions import RedisError
from sqlalchemy import (
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.exc import (
    IntegrityError,
    SQLAlchemyError,
)
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
)

from celery_app import celery_app
from tasks import factorial_task, sum_task

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

if DATABASE_URL is None:
    raise ValueError("A variável de ambiente DATABASE_URL não foi definida.")

engine = create_async_engine(
    DATABASE_URL,
    echo=False
)
SessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False
)

redis_client = redis.Redis(
    host="redis",
    port=6379,
    db=0,
    decode_responses=True,
    socket_connect_timeout=3,
    socket_timeout=3
)

MY_USER_ENV = os.getenv("MY_USER")
MY_PASSWORD_ENV = os.getenv("MY_PASSWORD")

if MY_USER_ENV is None:
    raise ValueError("A variável de ambiente MY_USER não foi definida.")

if MY_PASSWORD_ENV is None:
    raise ValueError("A variável de ambiente MY_PASSWORD não foi definida.")

MY_USER: str = MY_USER_ENV
MY_PASSWORD: str = MY_PASSWORD_ENV

security = HTTPBasic()


def auth_user(credentials: HTTPBasicCredentials = Depends(security)):
    is_username_correct = secrets.compare_digest(
        credentials.username, MY_USER
    )
    is_password_correct = secrets.compare_digest(
        credentials.password, MY_PASSWORD
    )

    if not (is_username_correct and is_password_correct):
        raise HTTPException(
            status_code=401,
            detail="Usuário ou senha incorretos",
            headers={"WWW-Authenticate": "Basic"}
        )


class Base(DeclarativeBase):
    pass


class BookDB(Base):
    __tablename__ = "Books"

    __table_args__ = (
        UniqueConstraint(
            "book_title",
            "book_author",
            name="uq_book_title_author"
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    book_title: Mapped[str] = mapped_column(index=True)
    book_author: Mapped[str] = mapped_column(index=True)
    book_release: Mapped[int] = mapped_column()


class Book(BaseModel):
    book_title: str = Field(min_length=1)
    book_author: str = Field(min_length=1)
    book_release: int = Field(gt=0)


class MessageResponse(BaseModel):
    message: str


class BookResponse(BaseModel):
    id: int
    book_title: str
    book_author: str
    book_release: int


class BookListResponse(BaseModel):
    page: int
    limit: int
    total: int
    books: list[BookResponse]


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        try:
            await redis_client.ping()
            print("Redis conectado com sucesso!")

        except RedisError:
            print("Redis indisponível. API iniciará sem cache.")

        yield

    finally:
        await redis_client.aclose()
        await engine.dispose()


app = FastAPI(
    title="API de livros",
    description="API para gerenciar catálogo de livros",
    version="1.0.0",
    lifespan=lifespan,
    contact={
        "name": "Matheus Gomes",
        "email": "mathgomes061@gmail.com"
    }
)


async def save_book_redis(book_id: int, book: Book):
    await redis_client.setex(
        f"book:id:{book_id}",
        30,
        book.model_dump_json()
    )


async def delete_book_redis(book_id: int):
    await redis_client.delete(f"book:id:{book_id}")


async def invalidate_books_cache():
    async for key in redis_client.scan_iter(match="books:*"):
        await redis_client.delete(key)


async def safe_save_book_redis(book_id: int, book: Book):
    try:
        await save_book_redis(book_id, book)
    except RedisError:
        print("Falha ao salvar no Redis.")


async def safe_delete_book_redis(book_id: int):
    try:
        await delete_book_redis(book_id)
    except RedisError:
        print("Falha ao excluir do Redis.")


async def safe_invalidate_books_cache():
    try:
        await invalidate_books_cache()
    except RedisError:
        print("Falha ao invalidar o cache.")


async def get_session_db():
    async with SessionLocal() as db:
        yield db


@app.get("/")
def home():
    return {"message": "API de livros funcionando!"}


async def external_call_1():
    await asyncio.sleep(2)
    return "Resultado chamada externa 1"


async def external_call_2():
    await asyncio.sleep(2)
    return "Resultado chamada externa 2"


async def external_call_3():
    await asyncio.sleep(2)
    return "Resultado chamada externa 3"


@app.get("/external-calls")
async def external_calls():
    result1, result2, result3 = await asyncio.gather(
        external_call_1(),
        external_call_2(),
        external_call_3()
    )

    return {
        "mensagem": "Todas as chamadas nas API's foram concluídas com sucesso",
        "resultado": [result1, result2, result3]
    }


@app.post("/calculate/sum")
def calculate_sum(a: int, b: int):
    task = sum_task.delay(a, b)
    return {
        "task_id": task.id,
        "message": "Tarefa de soma enviada para execução!"
    }


@app.post("/calculate/factorial")
def calculate_factorial(n: int):
    task = factorial_task.delay(n)
    return {
        "task_id": task.id,
        "message": "Tarefa de fatorial enviada para execução!"
    }


@app.get("/debug/redis")
async def check_books_redis(
    credentials: HTTPBasicCredentials = Depends(auth_user)
):
    books = []

    async for key in redis_client.scan_iter(match="book:id:*"):
        value = await redis_client.get(key)
        ttl = await redis_client.ttl(key)

        if value:
            books.append({
                "key": key,
                "type": "individual",
                "value": json.loads(value),
                "ttl": ttl
            })

    async for key in redis_client.scan_iter(match="books:page:*"):
        value = await redis_client.get(key)
        ttl = await redis_client.ttl(key)

        if value:
            books.append({
                "key": key,
                "type": "list",
                "value": json.loads(value),
                "ttl": ttl
            })

    return books


@app.get("/books", response_model=BookListResponse)
async def get_books(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=10, ge=1, le=100),
    db: AsyncSession = Depends(get_session_db),
    credentials: HTTPBasicCredentials = Depends(auth_user)
):

    stmt = (
        select(BookDB)
        .offset((page - 1) * limit)
        .limit(limit)
    )

    cache_key = f"books:page:*={page}&limit={limit}"

    try:
        cached = await redis_client.get(cache_key)

        if cached:
            return json.loads(cached)

    except (RedisError, json.JSONDecodeError):
        print("Cache indisponível ou inválido. Consultando banco de dados.")

    try:
        result = await db.scalars(stmt)
        books = result.all()

        total_books = await db.scalar(
            select(func.count()).select_from(BookDB)
        )

    except SQLAlchemyError:
        await db.rollback()

        raise HTTPException(
            status_code=500,
            detail="Erro ao consultar banco de dados"
        )

    response = {
        "page": page,
        "limit": limit,
        "total": total_books,
        "books": [
            {
                "id": book.id,
                "book_title": book.book_title,
                "book_author": book.book_author,
                "book_release": book.book_release
            }
            for book in books
        ]
    }

    try:
        await redis_client.setex(
            cache_key,
            30,
            json.dumps(response)
        )

    except RedisError:
        print("Não foi possível armazenar a listagem no Redis.")

    return response


@app.post("/add", response_model=MessageResponse)
async def post_books(
    book: Book,
    db: AsyncSession = Depends(get_session_db),
    credentials: HTTPBasicCredentials = Depends(auth_user)
):
    try:
        stmt = select(BookDB).where(
            BookDB.book_title == book.book_title,
            BookDB.book_author == book.book_author
        )

        result = await db.scalars(stmt)
        db_book = result.first()

        if db_book:
            raise HTTPException(
                status_code=400,
                detail="Esse livro já existe!"
            )

        new_book = BookDB(
            book_title=book.book_title,
            book_author=book.book_author,
            book_release=book.book_release
        )

        db.add(new_book)
        await db.commit()
        await db.refresh(new_book)

    except HTTPException:
        raise

    except IntegrityError:
        await db.rollback()

        raise HTTPException(
            status_code=400,
            detail="Esse livro já existe!"
        )

    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Erro ao salvar livro no banco de dados."
        )

    await safe_save_book_redis(new_book.id, book)
    await safe_invalidate_books_cache()

    return {"message": "O livro foi criado com sucesso!"}


@app.put("/update/{book_id}", response_model=MessageResponse)
async def put_books(
    book_id: int,
    book: Book,
    db: AsyncSession = Depends(get_session_db),
    credentials: HTTPBasicCredentials = Depends(auth_user)
):
    try:
        stmt = select(BookDB).where(BookDB.id == book_id)

        result = await db.scalars(stmt)
        db_book = result.first()

        if not db_book:
            raise HTTPException(
                status_code=404,
                detail="Esse livro não foi encontrado"
            )

        stmt_duplicate = select(BookDB).where(
            BookDB.book_title == book.book_title,
            BookDB.book_author == book.book_author,
            BookDB.id != book_id
        )

        result_duplicate = await db.scalars(stmt_duplicate)
        existing_book = result_duplicate.first()

        if existing_book:
            raise HTTPException(
                status_code=400,
                detail="Já existe outro livro com esse título e autor!"
            )

        db_book.book_title = book.book_title
        db_book.book_author = book.book_author
        db_book.book_release = book.book_release

        await db.commit()
        await db.refresh(db_book)

    except HTTPException:
        raise

    except IntegrityError:
        await db.rollback()

        raise HTTPException(
            status_code=400,
            detail="Já existe outro livro com esse título e autor!"
        )

    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Erro ao atualizar livro no banco de dados."
        )

    await safe_save_book_redis(db_book.id, book)
    await safe_invalidate_books_cache()

    return {
        "message": "As informações do livro foram atualizadas com sucesso!"
    }


@app.delete("/delete/{book_id}", response_model=MessageResponse)
async def delete_book(
    book_id: int,
    db: AsyncSession = Depends(get_session_db),
    credentials: HTTPBasicCredentials = Depends(auth_user)
):
    try:
        stmt = select(BookDB).where(BookDB.id == book_id)

        result = await db.scalars(stmt)
        db_book = result.first()

        if not db_book:
            raise HTTPException(
                status_code=404,
                detail="Esse livro não foi encontrado"
            )

        await db.delete(db_book)
        await db.commit()

    except HTTPException:
        raise

    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Erro ao deletar livro no banco de dados."
        )

    await safe_delete_book_redis(book_id)
    await safe_invalidate_books_cache()

    return {"message": "Seu livro foi deletado com sucesso!"}
