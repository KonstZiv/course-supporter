ЗАПУСК Б-1 (02.12) · Доручення: Білінг / Б-1 (02.12), зонд валюти Creem · Для: сесія «Білінг і відкриті курси»

# Зонд: у якій валюті адаптер Creem записує суму оплати

Гілка `probe/creem-currency` від `origin/main` `597eb73`. PR №750 (звіт партнера) ще **не злитий**:
його гілку `claude/keen-keller-96m0hy` (`f3681ef`) прочитано окремо. Код у `src/` не змінювався,
до API Creem запитів не було. Документацію Creem прочитано 2026-12-02.

## Висновок: (Б) — помилка є

Коли покупця списують у місцевій валюті, Creem передає `order.amount_paid` у `order.fx_currency`.
Адаптер записує цю суму з валютою `order.currency`, тобто з валютою ціни продукту (EUR).
Партія отримує суму в одній валюті, а позначку — іншої (наприклад, суму в шведських кронах із позначкою «EUR»).

Виправлення: `currency = order.fx_currency or order.currency`. Суму `amount_paid` не змінювати.

## 1. Код: звідки береться сума й валюта партії (`main` `597eb73`)

| Місце | Що там |
|---|---|
| `src/course_supporter/billing/payments/creem.py:146-150` | `_Order`: `id`, `amount_paid`, `currency`, `status`. Поля `fx_currency` немає, тому воно відкидається під час розбору. |
| `src/course_supporter/billing/payments/creem.py:401-402` | `amount_paid_minor=paid.order.amount_paid`, `currency=paid.order.currency` |
| `src/course_supporter/billing/payments/creem.py:43-47` | Таблиця подій у docstring: «`order.amount_paid` (tax included), `order.currency`» |
| `src/course_supporter/billing/payments/webhooks.py:358-363` | `ledger.credit_purchase(amount_paid_minor=event.amount_paid_minor, currency=event.currency)` → `billing_batches.amount_paid_minor`, `billing_batches.currency` |
| `src/course_supporter/billing/payments/webhooks.py:424-430` | Ті самі два значення потрапляють у рядок `billing_provider_events` (`amount_minor`, `currency`) |

Поля події: `object.order.amount_paid`, `object.order.currency`, де `object` — це об'єкт Checkout,
а `order` — об'єкт Order.

У PR №750 (`f3681ef`) з'являється `_Order.fx_currency`, але валюту партії він не змінює.
`creem.py:493` (`charged_as_priced = paid.order.fx_currency in (None, paid.order.currency)`) лише
відкидає `tax_minor` у разі оплати в іншій валюті (`creem.py:503`). Сума й далі записується з `order.currency`.

## 2. Документація Creem

Джерело — https://docs.creem.io/api-reference/endpoint/get-checkout (об'єкт `OrderEntity` у схемі
відповіді). Той самий опис є в https://docs.creem.io/api-reference/openapi.json, розділ
`components.schemas.OrderEntity`. Тексти наведено дослівно:

- `amount`: «The total amount of the order in `currency`, in the smallest currency unit»
- `sub_total`: «The subtotal of the order in `currency` …»
- `amount_paid`: «The amount paid for the order, in the smallest currency unit (cents: 1000 = $10.00). **In `fx_currency` when it is set (the buyer was charged in another currency than the product price), otherwise in `currency`.**»
- `tax_amount`, `discount_amount`, `amount_due`: те саме застереження, «In `fx_currency` when it is set …»
- `currency`: «Three-letter ISO currency code, in uppercase: **the currency of the product price (`amount`, `sub_total`)**. When the buyer was charged in another currency, `fx_currency` names it.»
- `fx_currency`: «Three-letter ISO code of the currency the buyer was charged in, when it differs from `currency`. `tax_amount`, `discount_amount`, `amount_due` and `amount_paid` are in this currency. Absent otherwise.» (nullable)
- `fx_amount`: «The order amount converted into `fx_currency` … Set only when the buyer was charged in another currency than the product price (local-currency checkout); absent otherwise.» (nullable)
- `fx_rate`: «Units of `fx_currency` per one unit of `currency` the order was priced at, conversion fee included …» (nullable)

Що саме приходить у вебхуку (за `openapi.json`): `WebhookCheckoutCompletedEventEntity.object` → `allOf CheckoutEntity`,
а `CheckoutEntity.order` → `allOf OrderEntity`. Отже, в `checkout.completed` приходить цей самий OrderEntity з полями `fx_*`.

Інші об'єкти зі схеми `openapi.json`:

- `RefundEntity.refund_amount`: «The refunded amount in `refund_currency` (**the currency the buyer was charged in**) …» — повернення приходить у валюті списання.
- `TransactionEntity`: полів `fx_*` немає. `currency` описано так: «Three-letter ISO currency code, in uppercase. Must be a supported currency.» Чи це валюта ціни, чи валюта списання, з документації **не зрозуміло**. Від цього залежить лише `creem-sync` із PR №750, див. §5.
- `DisputeEntity.amount` / `currency` описано без уточнення. Для нас це не важить: `dispute_hold` суму не використовує, лише записує її в журнал.

Окремої сторінки про оплату в місцевій валюті (як її вмикають, для яких країн) у документації немає:
перевірено `llms.txt`, `llms-full.txt`, розділи Features і Checkout. Сам механізм названо лише в описі
`fx_amount`: «local-currency checkout».

## 3. Тестові фікстури

- `tests/unit/test_billing_payments_creem.py:62-118` (`CHECKOUT_COMPLETED`) — це приклад зі сторінки
  https://docs.creem.io/code/webhooks. У ньому `currency: "EUR"`, `amount_paid: 1210`, `tax_amount: 210`,
  а **полів `fx_*` немає**. Так само без них `REFUND_CREATED` (`refund_currency: "EUR"`) і `DISPUTE_CREATED`.
- `tests/integration/test_billing_creem_db.py:~140-160`: `currency: "EUR"`, `amount_paid: PAID`, без `fx_*`.
- Поле `"mode": "local"` у прикладах означає середовище Creem, а не місцеву валюту.
- Єдиний тест з `fx_*` є лише в PR №750: `tests/unit/test_billing_payments_creem.py:659-666`. Він додає
  `fx_currency: "SEK"`, `fx_amount: 128195` і перевіряє тільки `tax_minor is None`. Сума 1210 у цьому тесті
  мовчки лишається з валютою «EUR», тож тест закріплює нинішню помилку, а не ловить її.

## 4. Що виправити

1. `creem.py` `_Order`: додати `fx_currency: str | None = None`. У PR №750 воно вже є.
2. `creem.py:402`: `currency=paid.order.fx_currency or paid.order.currency`. Суму `amount_paid_minor=paid.order.amount_paid` не змінювати.
3. Тоді `tax_amount` завжди в тій самій валюті, що й партія. Перевірка `charged_as_priced` з PR №750 (`creem.py:493,503`)
   стає зайвою: `tax_minor=paid.order.tax_amount`.
4. Docstring `creem.py:43-47` і README білінгу: «`order.amount_paid` у `fx_currency`, якщо вона є, інакше в `currency`».
5. Тести: фікстура з `fx_currency: "SEK"`. Подія має прийти з `currency == "SEK"` і незміненою сумою.
   `refund.created` з `refund_currency: "SEK"` має пройти перевірку валюти партії (`refunds.py:470`).
6. Можна, але для обліку не обов'язково: зберігати поряд `order.currency`, `amount` і `fx_rate`, щоб
   було видно ціну в EUR. Для звітів правильна пара — це (`amount_paid`, валюта списання).

Минулі партії з нашої бази не відновити: тіло вебхука не зберігається (`billing_provider_events` має
лише `body_sha256` і нормалізовані поля). Знайти підозрілі записи можна приблизно: ціни в каталозі
EUR 999/1499/3999/6999 без податку, тож для EUR-оплати `amount_paid_minor` не перевищує ціну × 1,27
(найвищий ПДВ у ЄС). Партія `provider='creem'` із сумою, вищою за цю межу, найімовірніше оплачена
в іншій валюті. Точно це видно лише в кабінеті Creem.

## 5. Які звіти зачіпає помилка (лише для замовлень із `fx_currency`)

Джерело помилки — `billing_batches.amount_paid_minor` / `currency`. Усе, що рахує гроші за партією, успадковує її:

- **`costs` і гроші по студентах** (`review_money.py:163-199` → `costs.py`, `students_money.py`): частка партії
  `units * amount_paid_minor / batch.units` додається до суми під `batch.currency`. Так крони чи злоті
  потрапляють у суму в EUR.
- **Воронка** (`funnel.py:234-242`, `purchased_money`): так само.
- **Повернення коштів** (`refunds.py:470`): `refund.created` приходить у валюті списання (`refund_currency`, напр. SEK),
  а партія записана з EUR. Через це `refund_at_provider` кидає `BillingInvalidError`, подія отримує стан FAILED,
  і одиниці не списуються. Повернення, зроблене в кабінеті Creem, журнал не відстежить.
- Видалення студента (`student_deletion/service.py:486-487`) і журнал аудиту (`audit.py:115`) показують ту саму хибну пару.

**Звіт партнера (PR №750)** зачіпається так:

- **Податок.** Для замовлення в іншій валюті `tax_minor` з вебхука свідомо не береться (`creem.py:503`).
  Тоді `creem-sync` бере податок із транзакції, але `provider_figures.py:293` записує його лише тоді,
  коли `found.currency == batch.currency`. Якщо валюта транзакції — це валюта списання (SEK), податок
  не запишеться ніколи (`other_currency`), бо партія позначена EUR. Після виправлення валюти партії
  валюти збіжуться. Але в документації не сказано, яку валюту має транзакція (див. §2).
- **Комісія за тарифом `provider_fees`** (`catalog.py:121-128` у PR №750: `round_half_up(amount_paid_minor × percent / 100) + fixed_minor[currency]`, де `currency` — валюта партії).
  Нині відсоток рахується від суми в кронах, а фіксована частина береться для EUR. EUR зараз має `null`,
  тому комісія взагалі не рахується, але щойно EUR зададуть, вийде змішана сума. Після виправлення партія
  буде в SEK, і для неї `fixed_minor` теж потрібен, інакше звіт покаже «тариф для SEK не задано».
  На https://creem.io/pricing фіксована частина вказана тільки як «40¢», і скільки Creem бере з оплати
  в місцевій валюті, невідомо.
- **Валові гроші (`gross`) і `net_minor` = gross − tax − fee** невірні, бо невірна сама сума.

## 6. Що перевірити оператору в кабінеті Creem

Помилку вже підтверджує документація, тож вирішувати, чи виправляти, ці перевірки не потрібно. Але без
них не закрити два пункти з §5:

1. Чи є в магазині замовлення, списані не в EUR (у замовленні видно валюту списання або курс)? Чи можна
   вимкнути оплату в місцевій валюті в налаштуваннях магазину?
2. Для одного такого замовлення: яку валюту й суму податку показує його транзакція (так, як її бачить
   `creem-sync`). Від цього залежить, чи спрацює `creem-sync` після виправлення.
3. Яку фіксовану комісію Creem бере з оплати в місцевій валюті (тариф `provider_fees`).
