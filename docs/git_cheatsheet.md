Шпаргалка по Git для transcriber_bot
Начало работы

Проверить настройки:git config --global user.name
git config --global user.email


Обновить с GitHub:git pull origin main


Проверить состояние:git status



Работа с кодом

Создать ветку:git checkout -b feature/имя


Редактировать в VSCode:code bot.py


Добавить изменения:git add bot.py


Сделать коммит:git commit -m "Сообщение"


Отправить:git push origin feature/имя



Завершение задачи

Перейти в main:git checkout main
git pull origin main


Объединить:git merge feature/имя
git push origin main


Удалить ветку:git branch -d feature/имя



Отмена ошибок

Отменить изменения файла:git restore bot.py


Отменить коммит:git reset --soft HEAD~1


Прервать rebase:git rebase --abort



Полезное

Просмотреть историю:git log


Проверить логи бота:cat bot.log


Запустить бот:python bot.py



