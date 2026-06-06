async def download_file(url: str, dest_path: str) -> None:
    """Скачивает файл по URL или через Google Drive API."""
    
    # Проверяем, это Google Drive API ссылка?
    if url.startswith("api://"):
        file_id = url.replace("api://", "")
        
        # Google Drive API ключ
        from config import GOOGLE_DRIVE_API_KEY
        
        if not GOOGLE_DRIVE_API_KEY:
            raise RuntimeError("Google Drive API ключ не настроен. Обратитесь к администратору.")
        
        # Сначала проверяем метаданные файла
        metadata_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?fields=id,name,size,capabilities,contentRestrictions&key={GOOGLE_DRIVE_API_KEY}"
        logger.debug(f"Checking metadata: {metadata_url}")
        
        async with aiohttp.ClientSession() as session:
            async with session.get(metadata_url) as resp:
                if resp.status == 200:
                    metadata = await resp.json()
                    logger.debug(f"File metadata: {metadata}")
                    
                    # Проверяем, можно ли скачивать
                    capabilities = metadata.get('capabilities', {})
                    if not capabilities.get('canDownload', True):
                        raise RuntimeError(
                            "❌ Скачивание файла запрещено владельцем.\n\n"
                            "💡 **Причины:**\n"
                            "• Владелец отключил скачивание\n"
                            "• Файл защищен политикой организации\n\n"
                            "🔧 **Решения:**\n"
                            "• Попросите владельца разрешить скачивание\n"
                            "• Загрузите файл напрямую в Telegram"
                        )
                    
                    # Проверяем ограничения контента
                    content_restrictions = metadata.get('contentRestrictions', [])
                    if content_restrictions:
                        logger.warning(f"Content restrictions found: {content_restrictions}")
                
                # Теперь пробуем скачать файл
                # Сначала без acknowledgeAbuse
                api_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&key={GOOGLE_DRIVE_API_KEY}"
                logger.debug(f"Downloading file: {api_url}")
                
                async with session.get(api_url) as resp:
                    logger.debug(f"Google Drive API response status: {resp.status}")
                    
                    if resp.status == 200:
                        with open(dest_path, 'wb') as f:
                            async for chunk in resp.content.iter_chunked(64*1024):
                                f.write(chunk)
                        logger.info(f"File downloaded successfully: {dest_path}")
                        
                    elif resp.status == 403:
                        # Пробуем с acknowledgeAbuse=true для больших файлов
                        api_url_with_abuse = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&acknowledgeAbuse=true&key={GOOGLE_DRIVE_API_KEY}"
                        logger.debug(f"Trying with acknowledgeAbuse: {api_url_with_abuse}")
                        
                        async with session.get(api_url_with_abuse) as resp2:
                            logger.debug(f"Google Drive API response with abuse: {resp2.status}")
                            
                            if resp2.status == 200:
                                with open(dest_path, 'wb') as f:
                                    async for chunk in resp2.content.iter_chunked(64*1024):
                                        f.write(chunk)
                                logger.info(f"File downloaded with acknowledgeAbuse: {dest_path}")
                            else:
                                error_text = await resp2.text()
                                logger.error(f"Google Drive API error with abuse {resp2.status}: {error_text}")
                                raise RuntimeError(
                                    "❌ Файл недоступен для скачивания.\n\n"
                                    "💡 **Возможные причины:**\n"
                                    "• Файл приватный (не публичный)\n"
                                    "• Владелец ограничил доступ\n"
                                    "• Файл требует авторизации\n"
                                    "• Файл слишком большой для сканирования\n\n"
                                    "🔧 **Решения:**\n"
                                    "• Настройте доступ «Все, у кого есть ссылка»\n"
                                    "• Загрузите файл напрямую в Telegram\n"
                                    "• Используйте YouTube или Dropbox"
                                )
                    else:
                        error_text = await resp.text()
                        logger.error(f"Google Drive API error {resp.status}: {error_text}")
                        raise RuntimeError(f"Не удалось скачать файл через API: {resp.status}")
    else:
        # Обычное скачивание по URL
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Не удалось скачать файл: {resp.status}")
                with open(dest_path, 'wb') as f:
                    async for chunk in resp.content.iter_chunked(1024):
                        f.write(chunk)
