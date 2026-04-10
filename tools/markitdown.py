from collections.abc import Generator
from typing import Any
import tempfile
import os

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage
from markitdown import MarkItDown
from markitdown._markitdown import ConverterRegistration
from markitdown.converters._pptx_converter import PptxConverter
from markitdown._base_converter import DocumentConverterResult
from pptx import Presentation
import io


class RobustPptxConverter(PptxConverter):
    """自定义 PPTX 转换器，跳过不支持的 shape 类型，继续处理其他内容"""
    
    def convert_stream(self, stream, **kwargs):
        """直接使用容错转换，不尝试原始方法以避免超时"""
        return self._robust_convert(stream, **kwargs)
    
    def _robust_convert(self, stream, **kwargs):
        """容错转换：跳过不支持的 shape，提取能提取的内容"""
        try:
            # 重置流位置
            stream.seek(0)
            prs = Presentation(stream)
            markdown_parts = []
            
            for slide_index, slide in enumerate(prs.slides, 1):
                markdown_parts.append(f"\n## 幻灯片 {slide_index}\n")
                
                for shape_index, shape in enumerate(slide.shapes, 1):
                    try:
                        # 处理文本框 - 注意：访问 shape 属性可能抛出 NotImplementedError
                        if shape.has_text_frame:
                            text = shape.text.strip()
                            if text:
                                markdown_parts.append(text)
                                markdown_parts.append("")  # 空行分隔
                        
                        # 处理表格
                        if shape.has_table:
                            markdown_parts.append(self._convert_table(shape.table))
                            markdown_parts.append("")
                            
                    except NotImplementedError:
                        # 跳过不支持的 shape 类型（如图表、SmartArt等）
                        continue
                    except Exception as shape_error:
                        # 记录错误但继续处理下一个 shape
                        print(f"警告：跳过幻灯片 {slide_index} 中的 shape {shape_index}: {shape_error}")
                        continue
            
            content = "\n".join(markdown_parts)
            if not content.strip():
                content = "该 PPTX 文件未能提取到文本内容（可能包含大量图片或特殊图形）"
            
            return DocumentConverterResult(
                markdown=content
            )
        except NotImplementedError:
            # 重新抛出的 NotImplementedError 会被 MarkItDown 捕获
            # 所以我们需要捕获它并返回正常结果
            return DocumentConverterResult(
                markdown="PPTX 转换遇到不支持的内容类型，已跳过"
            )
        except Exception as e:
            # 如果完全失败，返回错误信息
            return DocumentConverterResult(
                markdown=f"PPTX 转换失败: {str(e)}"
            )
    
    def _convert_table(self, table):
        """将 PPTX 表格转换为 Markdown 表格"""
        try:
            rows = []
            for row_idx, row in enumerate(table.rows):
                cells = [cell.text.strip() for cell in row.cells]
                rows.append(cells)
            
            if not rows:
                return ""
            
            # 构建 Markdown 表格
            markdown = "| " + " | ".join(rows[0]) + " |\n"
            markdown += "| " + " | ".join(["---"] * len(rows[0])) + " |\n"
            for row in rows[1:]:
                markdown += "| " + " | ".join(row) + " |\n"
            
            return markdown
        except Exception as e:
            return f"[表格转换失败: {str(e)}]"

class MarkitdownTool(Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage, None, None]:
        files = tool_parameters.get('files', [])
        
        # Handle empty files array
        if not files:
            yield self.create_text_message("No files provided")
            yield self.create_json_message({
                "status": "error",
                "message": "No files provided",
                "results": []
            })
            return

        results = []
        json_results = []
        
        # Process each file
        for file in files:
            try:
                file_extension = file.extension if file.extension else '.tmp'
                
                with tempfile.NamedTemporaryFile(delete=False, suffix=file_extension) as temp_file:
                    temp_file.write(file.blob)
                    temp_file_path = temp_file.name
                
                try:
                    md = MarkItDown()
                    result = md.convert(temp_file_path)
                    
                    # Create blob message for backward compatibility
                    yield self.create_blob_message(
                        result.text_content.encode(),
                        meta={
                            "mime_type": "text/markdown",
                        },
                    )
                    
                    if result and hasattr(result, 'text_content'):
                        results.append({
                            "filename": file.filename,
                            "content": result.text_content
                        })
                        
                        # Add to JSON results
                        json_results.append({
                            "filename": file.filename,
                            "original_format": file_extension.lstrip('.'),
                            "markdown_content": result.text_content,
                            "status": "success"
                        })
                    else:
                        error_msg = f"Conversion failed for file {file.filename}. Result: {result}"
                        yield self.create_text_message(text=error_msg)
                        json_results.append({
                            "filename": file.filename,
                            "original_format": file_extension.lstrip('.'),
                            "error": error_msg,
                            "status": "error"
                        })
                        
                except Exception as conversion_error:
                    # 如果是 PPTX 文件且转换失败，尝试使用容错转换器降级处理
                    if file_extension.lower() in ['.pptx']:
                        print(f"PPTX 转换失败，尝试使用容错转换器: {conversion_error}")
                        try:
                            from io import BytesIO
                            from markitdown._stream_info import StreamInfo
                            
                            # 读取文件内容
                            with open(temp_file_path, 'rb') as f:
                                file_content = f.read()
                            
                            # 使用容错转换器
                            robust_converter = RobustPptxConverter()
                            stream = BytesIO(file_content)
                            stream_info = StreamInfo(
                                mimetype="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                                extension=".pptx",
                                filename=file.filename
                            )
                            
                            result = robust_converter.convert_stream(stream, stream_info=stream_info)
                            
                            print(f"容错转换成功: {len(result.markdown)} 字符")
                            
                            # Create blob message
                            yield self.create_blob_message(
                                result.markdown.encode(),
                                meta={
                                    "mime_type": "text/markdown",
                                },
                            )
                            
                            results.append({
                                "filename": file.filename,
                                "content": result.markdown
                            })
                            
                            json_results.append({
                                "filename": file.filename,
                                "original_format": file_extension.lstrip('.'),
                                "markdown_content": result.markdown,
                                "status": "success",
                                "converted_by": "RobustPptxConverter"
                            })
                            
                        except Exception as robust_error:
                            # 容错转换也失败了
                            error_msg = f"PPTX 容错转换也失败: {str(robust_error)}"
                            print(error_msg)
                            yield self.create_text_message(text=error_msg)
                            json_results.append({
                                "filename": file.filename,
                                "original_format": file_extension.lstrip('.'),
                                "error": error_msg,
                                "status": "error"
                            })
                    else:
                        # 非 PPTX 文件，直接报错
                        error_msg = f"Error processing file {file.filename}: {str(conversion_error)}"
                        yield self.create_text_message(text=error_msg)
                        json_results.append({
                            "filename": file.filename,
                            "original_format": file_extension.lstrip('.'),
                            "error": error_msg,
                            "status": "error"
                        })
                        
                finally:
                    if os.path.exists(temp_file_path):
                        os.unlink(temp_file_path)
                        
            except Exception as e:
                error_msg = f"Error processing file {file.filename}: {str(e)}"
                yield self.create_text_message(text=error_msg)
                json_results.append({
                    "filename": file.filename,
                    "original_format": file_extension.lstrip('.'),
                    "error": error_msg,
                    "status": "error"
                })
        
        # Create JSON response
        json_response = {
            "status": "success" if len(results) > 0 else "error",
            "total_files": len(files),
            "successful_conversions": len(results),
            "results": json_results
        }
        yield self.create_json_message(json_response)
        
        # Return text results based on number of files processed (for backward compatibility)
        if len(results) == 0:
            yield self.create_text_message("No files were successfully processed")
        elif len(results) == 1:
            yield self.create_text_message(results[0]["content"])
        else:
            combined_content = ""
            for idx, result in enumerate(results, 1):
                combined_content += f"\n{'='*50}\n"
                combined_content += f"File {idx}: {result['filename']}\n"
                combined_content += f"{'='*50}\n\n"
                combined_content += result['content']
                combined_content += "\n\n"
            
            yield self.create_text_message(combined_content.strip())
