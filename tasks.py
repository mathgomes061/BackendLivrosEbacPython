from celery_app import celery_app
import time


@celery_app.task(bind=True)
def sum_task(self, a, b):
    time.sleep(3)
    return a + b


@celery_app.task(bind=True)
def factorial_task(self, n):
    time.sleep(3)
    if n < 0:
        raise ValueError("Número negativo não permitido!")

    result = 1

    for i in range(2, n + 1):
        result *= i

    return result
